// SPDX-License-Identifier: Apache-2.0
#include "app_opus.h"

#include <string.h>

#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/idf_additions.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "opus.h"

static const char *TAG = "app_opus";

/* 24 kbps：16 kHz 单声道语音在这个码率下 ASR 基本无损，占用约 3 KB/s。
 * 想更省可以降到 16 kbps（2 KB/s），再低识别率开始掉。 */
#define APP_OPUS_BITRATE 24000
/* 0=最省 10=最好。定点 C 实现上复杂度每加 1 都多一成 CPU。先取 1（几乎最省），
 * 24 kbps 下语音可懂度已经够 ASR 用。 */
#define APP_OPUS_COMPLEXITY 1
/* 一帧编码耗时的上限。40 ms 的节拍里编码最多占一半，剩下的留给发送和调度。 */
#define APP_OPUS_TEST_BUDGET_US 20000
/* 连续多少帧超预算才判定"跑不动"。偶发抖动（WiFi 抢占、日志刷屏）不该被误杀，
 * 而 20 帧 × 40 ms = 800 ms 的持续超预算已经够说明问题了。 */
#define APP_OPUS_SLOW_LIMIT 20

/* ---- 编码线程的栈 ---------------------------------------------------------
 *
 * 2026-11-30 晚设备连着两次被顶进 recovery，coredump 给的现场是：
 *   audio_task → task_stream → push_uplink → app_opus_encode
 *   → opus_encode → opus_encode_frame_native → silk_Encode → silk_encode_frame_FIX
 *   mcause=27（ETS_ASSIST_DEBUG_INUM，即 IDF 的 CONFIG_ESP_SYSTEM_HW_STACK_GUARD
 *   硬件栈保护），pxStack=0x2f06c9b4、崩在 0x2f06c640 —— 已经越过栈底。
 *
 * 从 TCB 里读出来的事实：12884 B 的栈吃了 12928 B，**Opus 编码链要 ~13 KB**。
 * app_audio 原先只有 4 KB（第二次试到 12 KB 仍然差一点），所以这里给它一条
 * 独立的、够大的工作线程，采集任务只负责搬运，谁也别挤谁。
 *
 * 🔴 这 24 KB **必须放在 PSRAM**：放在内部 RAM 的版本能跑起来，但把内部 RAM
 * 挤到 `bsp_audio_init failed: ESP_ERR_NO_MEM`——音频硬件直接起不来，表现是
 * 协议连上了却上行 0 帧（2026-11-30 23:0x 实测）。内部 RAM 只剩 50 多 KB，
 * 一条 24 KB 的栈就是四成，I2S/codec 的 DMA 就没得用了。
 * `CONFIG_SPIRAM_ALLOW_STACK_EXTERNAL_MEMORY=y` 已经开着，PSRAM 这边 13 MB
 * 富余，栈放这里最合适；TCB 仍留在内部 RAM（xTaskCreateWithCaps 的约定）。
 *
 * 🔴 上一版的教训：自测跑在 main 任务上（当时还剩 19 KB 栈），水位漂亮得很、
 * 一路放行，结果真编码换到 4 KB 的任务里立刻炸。**自测必须跑在跟真实编码同样
 * 大的栈上，而且得是同一种内存**——这一版自测就在这条 PSRAM 栈的工作线程里做，
 * 量到的耗时也就顺带验证了"PSRAM 栈会不会把编码拖慢"。 */
#define APP_OPUS_TASK_STACK 24576
/* 编码之后至少还要剩这么多栈才算安全。13 KB 需求 + 4 KB 余量 = 17 KB 占用时
 * 只剩 7.5 KB，仍然通过；真缩到只剩 1 KB 就说明估错了，宁可关掉 Opus。 */
#define APP_OPUS_MIN_HEADROOM 4096
/* 队列深度。40 ms 一帧，4 帧 = 160 ms 缓冲，够吸收日志/GC 级别的抖动。
 * 再深只会把延迟堆起来——同传里延迟比丢帧更伤体验。 */
#define APP_OPUS_QUEUE_DEPTH 4

static OpusEncoder *s_enc;
static int s_bitrate = APP_OPUS_BITRATE;

static QueueHandle_t s_q;
static SemaphoreHandle_t s_bringup_done;
static volatile bool s_ready;
static app_opus_sink_fn s_sink;

static int s_frames;
static int s_slow_streak;
static int s_slow_total;
static int64_t s_max_us;

static void opus_give_up(const char *why)
{
    ESP_LOGE(TAG, "%s after %d frames (max %lld us, slow %d) -> raw PCM from now on",
             why, s_frames, (long long)s_max_us, s_slow_total);
    opus_encoder_destroy(s_enc);
    s_enc = NULL;
    s_ready = false;
}

/* 建编码器 + 三帧实测 + 栈水位检查。返回 ESP_OK 才允许启用 Opus。
 * 必须跑在 APP_OPUS_TASK_STACK 那么大的栈上，否则测不出栈问题。 */
static esp_err_t opus_bringup(void)
{
    int err = OPUS_OK;
    s_enc = opus_encoder_create(APP_OPUS_SAMPLE_RATE, APP_OPUS_CHANNELS,
                                OPUS_APPLICATION_VOIP, &err);
    if (s_enc == NULL || err != OPUS_OK) {
        ESP_LOGE(TAG, "opus_encoder_create failed: %d (%s)", err, opus_strerror(err));
        s_enc = NULL;
        return ESP_FAIL;
    }

    /* 每一项都单独记日志：失败不致命（有默认值），但排查音质问题时要知道
     * 到底哪一项没设上。
     *
     * 不做 inband FEC / packet-loss：这两项都会让编码器多算一遍，40 ms 的
     * 节拍下算力很紧。丢包容错交给 TCP——上行本来就是可靠传输，FEC 是为
     * UDP 场景准备的，这里纯属白烧 CPU。 */
    const struct {
        const char *name;
        int rc;
    } ctl[] = {
        {"bitrate",    opus_encoder_ctl(s_enc, OPUS_SET_BITRATE(APP_OPUS_BITRATE))},
        {"complexity", opus_encoder_ctl(s_enc, OPUS_SET_COMPLEXITY(APP_OPUS_COMPLEXITY))},
        {"dtx",        opus_encoder_ctl(s_enc, OPUS_SET_DTX(0))},
        {"vbr",        opus_encoder_ctl(s_enc, OPUS_SET_VBR(1))},
        {"signal",     opus_encoder_ctl(s_enc, OPUS_SET_SIGNAL(OPUS_SIGNAL_VOICE))},
    };
    for (size_t i = 0; i < sizeof(ctl) / sizeof(ctl[0]); ++i) {
        if (ctl[i].rc != OPUS_OK) {
            ESP_LOGW(TAG, "ctl %s failed: %d", ctl[i].name, ctl[i].rc);
        }
    }

    opus_int32 actual = 0;
    if (opus_encoder_ctl(s_enc, OPUS_GET_BITRATE(&actual)) == OPUS_OK) {
        s_bitrate = (int)actual;
    }
    ESP_LOGI(TAG, "opus encoder ready: %d Hz mono, %d ms/frame, %d bps, complexity %d",
             APP_OPUS_SAMPLE_RATE, APP_OPUS_FRAME_MS, s_bitrate, APP_OPUS_COMPLEXITY);

    /* ---- 三帧实测 -------------------------------------------------------
     * 用静音而不是真人语音：VBR 下静音包最短、编码最快，所以量到的是**下限**，
     * 拿它当"最快也要多久"来判断跑不跑得动，方向是保守的。
     *
     * 这一步会让编码器里留下三帧静音的状态，测完必须 OPUS_RESET_STATE，
     * 否则正式音频的头 120 ms 会被这段测试数据污染。 */
    static uint8_t scratch[APP_OPUS_FRAME_BYTES] __attribute__((aligned(4)));
    static uint8_t packet[APP_OPUS_MAX_PACKET] __attribute__((aligned(4)));
    memset(scratch, 0, sizeof(scratch));
    const int64_t t0 = esp_timer_get_time();
    int probe_bytes = 0;
    for (int i = 0; i < 3; ++i) {
        probe_bytes = opus_encode(s_enc, (const opus_int16 *)(const void *)scratch,
                                  APP_OPUS_FRAME_SAMPLES, packet, sizeof(packet));
    }
    const int64_t probe_us = (esp_timer_get_time() - t0) / 3;
    const unsigned headroom = (unsigned)(uxTaskGetStackHighWaterMark(NULL) *
                                         sizeof(StackType_t));
    opus_encoder_ctl(s_enc, OPUS_RESET_STATE);

    if (probe_bytes < 0) {
        ESP_LOGE(TAG, "probe encode failed: %d (%s)", probe_bytes,
                 opus_strerror(probe_bytes));
        opus_encoder_destroy(s_enc);
        s_enc = NULL;
        return ESP_FAIL;
    }

    ESP_LOGI(TAG, "probe: %lld us/frame (%d B pkt), budget %d us, "
             "stack headroom %u B on a %d B stack",
             (long long)probe_us, probe_bytes, APP_OPUS_TEST_BUDGET_US,
             headroom, APP_OPUS_TASK_STACK);

    if (probe_us > APP_OPUS_TEST_BUDGET_US) {
        ESP_LOGW(TAG, "encode too slow for a %d ms frame; falling back to raw PCM",
                 APP_OPUS_FRAME_MS);
        opus_encoder_destroy(s_enc);
        s_enc = NULL;
        return ESP_FAIL;
    }
    if (headroom < APP_OPUS_MIN_HEADROOM) {
        /* 这条就是 11-30 那两次 recovery 的护栏：栈不够就别启用。 */
        ESP_LOGW(TAG, "only %u B of stack left after encoding (need %d); "
                 "falling back to raw PCM to avoid an overflow",
                 headroom, APP_OPUS_MIN_HEADROOM);
        opus_encoder_destroy(s_enc);
        s_enc = NULL;
        return ESP_FAIL;
    }
    return ESP_OK;
}

/* 工作线程：bring-up，然后一帧一帧地从队列里取、编码、交给 sink。
 *
 * 🔴 为什么不让音频任务直接调编码：见 APP_OPUS_TASK_STACK 的注释。另外编码
 * 放在这里之后，编码再慢也只是让队列堆积（然后丢最旧的），不会拖慢麦克风采集。 */
static void opus_task(void *arg)
{
    (void)arg;
    const esp_err_t rc = opus_bringup();
    s_ready = (rc == ESP_OK);
    xSemaphoreGive(s_bringup_done);

    if (!s_ready) {
        /* bring-up 失败：线程就地退出。采集侧看到 app_opus_ready()==false，
         * 会自动改发裸 PCM，整机功能不受影响。 */
        vTaskDelete(NULL);
        return;
    }

    static uint8_t pcm[APP_OPUS_FRAME_BYTES] __attribute__((aligned(4)));
    static uint8_t packet[APP_OPUS_MAX_PACKET] __attribute__((aligned(4)));

    for (;;) {
        if (xQueueReceive(s_q, pcm, portMAX_DELAY) != pdTRUE) {
            continue;
        }
        if (s_enc == NULL) {
            continue;
        }
        const int64_t t0 = esp_timer_get_time();
        const int n = opus_encode(s_enc, (const opus_int16 *)(const void *)pcm,
                                  APP_OPUS_FRAME_SAMPLES, packet,
                                  (opus_int32)sizeof(packet));
        const int64_t us = esp_timer_get_time() - t0;

        if (n < 0) {
            ESP_LOGW(TAG, "opus_encode failed: %d (%s)", n, opus_strerror(n));
            continue;
        }
        s_frames++;
        if (us > s_max_us) {
            s_max_us = us;
        }
        /* 运行时熔断：启动自测证明不了长期稳定（温度、WiFi 抢占、日志刷屏都会
         * 让某一帧突然变慢）。连续 20 帧超预算就判定跑不动，退回裸 PCM。 */
        if (us > APP_OPUS_TEST_BUDGET_US) {
            s_slow_total++;
            if (++s_slow_streak >= APP_OPUS_SLOW_LIMIT) {
                s_slow_streak = 0;
                opus_give_up("encode kept overrunning its budget");
                continue;
            }
        } else {
            s_slow_streak = 0;
        }
        if (s_sink != NULL && n > 0) {
            (void)s_sink(packet, (uint32_t)n);
        }
        /* 每 1500 帧（约 1 分钟）报一次账：正常情况 max 应该稳在预算的 1/3 以内，
         * 栈余量也应该还是 bring-up 时那个数。 */
        if ((s_frames % 1500) == 0) {
            ESP_LOGI(TAG, "stats: %d frames, max %lld us, slow %d, stack free %u B",
                     s_frames, (long long)s_max_us, s_slow_total,
                     (unsigned)(uxTaskGetStackHighWaterMark(NULL) * sizeof(StackType_t)));
        }
    }
}

esp_err_t app_opus_init(void)
{
    if (s_q != NULL) {
        return s_ready ? ESP_OK : ESP_FAIL;
    }

    /* 队列也放 PSRAM：1280 B × 4 = 5 KB，放内部 RAM 同样是白占。每 40 ms
     * 搬 1280 B（32 KB/s），PSRAM 完全跟得上。 */
    s_q = xQueueCreateWithCaps(APP_OPUS_QUEUE_DEPTH, APP_OPUS_FRAME_BYTES,
                              MALLOC_CAP_SPIRAM);
    s_bringup_done = xSemaphoreCreateBinary();
    if (s_q == NULL || s_bringup_done == NULL) {
        ESP_LOGE(TAG, "cannot allocate opus queue/semaphore");
        goto fail;
    }
    /* 栈要 PSRAM（见 APP_OPUS_TASK_STACK 的注释：放内部 RAM 会把 I2S 的
     * 内存挤爆）。创建失败就退回裸 PCM，设备照样能用，只是上行 32 KB/s。 */
    if (xTaskCreateWithCaps(opus_task, "app_opus", APP_OPUS_TASK_STACK, NULL, 5, NULL,
                            MALLOC_CAP_SPIRAM) != pdPASS) {
        ESP_LOGE(TAG, "cannot spawn opus task (%d B stack in PSRAM)",
                 APP_OPUS_TASK_STACK);
        goto fail;
    }
    /* bring-up 正常几十毫秒内结束。给 8 s 只是防呆（首次建编码器要申请不少堆）。 */
    if (xSemaphoreTake(s_bringup_done, pdMS_TO_TICKS(8000)) != pdTRUE) {
        /* 注意：超时不要 vTaskDelete(NULL)——那删的是调用者（main）。
         * 编码线程可能只是慢，让它自生自灭；队列留着，采集侧会一直走裸 PCM。 */
        ESP_LOGE(TAG, "opus bring-up timed out");
        s_ready = false;
        return ESP_FAIL;
    }
    return s_ready ? ESP_OK : ESP_FAIL;

fail:
    if (s_q != NULL) {
        vQueueDeleteWithCaps(s_q);
        s_q = NULL;
    }
    if (s_bringup_done != NULL) {
        vSemaphoreDelete(s_bringup_done);
        s_bringup_done = NULL;
    }
    s_ready = false;
    return ESP_FAIL;
}

void app_opus_set_sink(app_opus_sink_fn fn)
{
    s_sink = fn;
}

bool app_opus_submit(const uint8_t *pcm, uint32_t bytes)
{
    if (!s_ready || s_q == NULL || pcm == NULL || bytes != APP_OPUS_FRAME_BYTES) {
        return false;
    }
    /* 超时 0：绝不阻塞采集任务。丢一帧的后果只是那 40 ms 走裸 PCM 或直接没有，
     * 而阻塞一帧的后果是麦克风缓冲区堆积、时序整体错位。 */
    return xQueueSend(s_q, pcm, 0) == pdTRUE;
}

bool app_opus_ready(void)
{
    return s_ready;
}

int app_opus_bitrate(void)
{
    return s_bitrate;
}
