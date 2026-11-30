// SPDX-License-Identifier: Apache-2.0

#include "app_audio.h"

#include <math.h>
#include <stdlib.h>
#include <string.h>

#include "bsp/esp_mosaico.h"
#include "driver/i2s_std.h"
#include "esp_codec_dev.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "driver/gpio.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"
#include "freertos/task.h"

static const char *TAG = "app_audio";

/* 保持 4 KB：这条任务只做"读 I2S → 下混 → 入队"和播放，栈一直够用。
 *
 * 2026-11-30 一度把它加到 12 KB，是因为上行改 Opus 后 coredump 指到
 * `audio_task → task_stream → push_uplink → app_opus_encode → ... → silk_Encode`
 * 越界（mcause=27，IDF 的硬件栈保护）。但真因不是这条任务小气，而是**编码
 * 根本不该待在这里**：从 TCB 读出来的实测值是 Opus 编码链要 ~13 KB 栈，
 * 加到 12 KB 都不够，而且编码一慢就拖累麦克风采集。
 *
 * 结论：编码搬去 app_opus 自己的线程（24 KB 栈），这里恢复 4 KB——上行回调
 * 现在只是 xQueueSend(超时 0)，深不到几十字节。 */
#define AUDIO_TASK_STACK_BYTES 4096
/* 必须高于 UI/网络等任务：DMA 只有几十毫秒余量，被抢占就是丢帧。 */
#define AUDIO_TASK_PRIORITY    12
#define AUDIO_READ_RETRY_MS    10
#define AUDIO_LEVEL_FULL_SCALE 32768.0f
/* 线性峰值在人声下只有 10%~20%，压成 dBFS 后电平条才有可用的动态范围。 */
#define AUDIO_LEVEL_FLOOR_DB   60.0f
/* 持续满幅 100 ms 判为啸叫，音量按步降；安静 5 s 后再缓慢回升。 */
#define AUDIO_HOWL_PEAK        30000
#define AUDIO_HOWL_FRAMES      5
#define AUDIO_TRIM_STEP        25
#define AUDIO_TRIM_MIN         25
#define AUDIO_RECOVER_FRAMES   250
/* 低于该峰值（约 -48 dBFS）视为底噪，输出静音，减小环路增益。 */
#define AUDIO_GATE_PEAK        120
#define AUDIO_GATE_SLEW        0.2f
/* 播放结束后静默再排空：等喇叭尾音与房间混响衰减，避免下一段录到上一段。
 * 只排空 DMA 深度（约 30~90 ms）就够，排太多等于主动丢掉用户刚说的话。 */
#define AUDIO_PLAYBACK_SETTLE_MS 60
/* 句内等下一帧的上限。下行帧 40 ms 一帧，正常间隔就在 40 ms 上下；
 * 超过这个时间还没来就算这句播完了，才做 settle + 排空麦克风。
 * 取太短会在句中断流处反复切回采集，取太长等于白白停麦克风。
 * 局域网 140 ms 够用；公网中继（跨境/移动热点）上 200~400 ms 的停顿很常见，
 * 140 ms 会让设备把一句话判成两句，中间插进 settle+flush 的 100 ms 静默。 */
#define AUDIO_PLAY_STREAM_IDLE_MS 200
#define AUDIO_FLUSH_CHUNKS     2
/* 统计日志不能进采集内环：UART 一行几十字节要几毫秒，会顶掉 DMA。 */
#define AUDIO_LOG_FRAMES       250
/* 下行播放队列深度：40 ms/帧 → 20 帧约 800 ms 抖动余量。
 * 中继侧的喂帧节拍只能做到"平均 40 ms"，公网一抖就是几十上百毫秒的空档，
 * 队列浅了必然把 DMA 吃空，听感就是断续。20 帧 × 1282 B ≈ 26 KB，换得回来。 */
#define AUDIO_PLAY_QUEUE_DEPTH 20
/* 起播前先垫够帧数：把网络抖动变成"晚一点开口"而不是"播到一半没声"。
 * 中继每句开头会连发 3 帧垫帧，所以等 5 帧大约只多花 80 ms。 */
#define AUDIO_PLAY_PREBUFFER      5
#define AUDIO_PLAY_PREBUFFER_MS   120

typedef struct {
    uint16_t len;
    uint8_t  data[APP_AUDIO_MAX_PLAY_BYTES];
} play_item_t;

struct app_audio {
    app_audio_config_t cfg;
    esp_codec_dev_handle_t mic;
    esp_codec_dev_handle_t speaker;
    uint8_t *chunk;
    TaskHandle_t task;
    SemaphoreHandle_t lock;
    app_audio_stats_t stats;
    volatile bool stop_requested;
    bool hardware_ready;
    uint8_t *loop_buf;     /* 半双工录制缓冲，NULL 表示走连续回环 */
    uint32_t loop_bytes;
    int volume_trim_pct;   /* 反馈自愈后的音量百分比，100 = 原始音量 */
    uint32_t loud_frames;
    uint32_t quiet_frames;
    float gate_gain;       /* 0..1 平滑噪声门，避免硬切造成咔哒声 */

    /* M1 流式形态（注册上行回调后启用） */
    app_audio_uplink_fn uplink;
    void *uplink_ctx;
    uint8_t *mono_acc;       /* 下混后的单声道累积区，攒满一帧交给上行 */
    uint32_t uplink_bytes;   /* 一帧上行字节数 */
    QueueHandle_t playq;     /* 下行单声道帧队列 */
    uint8_t *stereo_buf;     /* 播放前单声道→立体声展开区 */
    play_item_t *play_in;    /* 写队列用的暂存（调用方任务独占） */
    play_item_t *play_out;   /* 出队列用的暂存（音频任务独占） */
};

static uint32_t frame_bytes_for(const app_audio_config_t *cfg){
    const uint32_t samples = cfg->sample_rate_hz * cfg->frame_ms / 1000U;
    return samples * cfg->channels * (uint32_t)(cfg->bits_per_sample / 8U);
}

static esp_err_t codec_check(int ret, const char *operation)
{
    if (ret == ESP_CODEC_DEV_OK) {
        return ESP_OK;
    }
    ESP_LOGE(TAG, "%s failed (codec error=%d)", operation, ret);
    return ESP_FAIL;
}

void app_audio_config_default(app_audio_config_t *out)
{
    if (!out) {
        return;
    }
    *out = (app_audio_config_t){
        /* 16 kHz：BSP 的 DMA 深度按帧数固定（6×240 帧），16k 下容错 90 ms，
         * 48k 只有 30 ms，读任务一被打断就丢帧。 */
        .sample_rate_hz = 16000,
        .bits_per_sample = 16,
        .channels = 2,
        .frame_ms = 20,
        .chunk_bytes = 0,
        .in_gain_db = 18.0f,
        .out_volume = 88,
        .playback_gain = 6.0f,
        .half_duplex = true,
        .capture_ms = 2000,
        .uplink_frame_ms = 40,
        /* 调试开关：M0 已验收，出货形态保持安静；排障时临时置 true。 */
        .self_test_tone = false,
        .adc_probe = false,
    };
}

static bool config_is_valid(const app_audio_config_t *cfg, uint32_t *chunk_bytes)
{
    if (cfg->sample_rate_hz < 8000 || cfg->sample_rate_hz > 48000) {
        return false;
    }
    if (cfg->bits_per_sample != 16 || (cfg->channels != 1 && cfg->channels != 2)) {
        return false;
    }
    if (cfg->frame_ms < 10 || cfg->frame_ms > 100) {
        return false;
    }
    const uint32_t derived = frame_bytes_for(cfg);
    if (derived == 0 || derived > APP_AUDIO_MAX_CHUNK_BYTES) {
        return false;
    }
    if (cfg->chunk_bytes != 0 && cfg->chunk_bytes != derived) {
        return false;
    }
    /* 上行帧必须由整数个 I2S 块拼成，否则累积区会越界或残留半帧。 */
    if (cfg->uplink_frame_ms == 0 || cfg->uplink_frame_ms % cfg->frame_ms != 0) {
        return false;
    }
    const uint32_t uplink = cfg->sample_rate_hz * cfg->uplink_frame_ms / 1000U * sizeof(int16_t);
    if (uplink == 0 || uplink > APP_AUDIO_MAX_PLAY_BYTES) {
        return false;
    }
    *chunk_bytes = derived;
    return true;
}

/* 上行一帧的字节数（单声道、16 bit）。 */
static uint32_t uplink_bytes_for(const app_audio_config_t *cfg)
{
    return cfg->sample_rate_hz * cfg->uplink_frame_ms / 1000U * sizeof(int16_t);
}

esp_err_t app_audio_create(const app_audio_config_t *cfg, app_audio_handle_t *out)
{
    if (!out) {
        return ESP_ERR_INVALID_ARG;
    }
    *out = NULL;

    app_audio_config_t local;
    if (cfg) {
        local = *cfg;
    } else {
        app_audio_config_default(&local);
    }
    uint32_t chunk_bytes = 0;
    if (!config_is_valid(&local, &chunk_bytes)) {
        ESP_LOGE(TAG, "invalid config (rate=%u bits=%u ch=%u frame=%ums)",
                 (unsigned)local.sample_rate_hz, (unsigned)local.bits_per_sample,
                 (unsigned)local.channels, (unsigned)local.frame_ms);
        return ESP_ERR_INVALID_ARG;
    }

    struct app_audio *state = calloc(1, sizeof(*state));
    if (!state) {
        return ESP_ERR_NO_MEM;
    }
    state->cfg = local;
    state->lock = xSemaphoreCreateMutex();
    state->chunk = heap_caps_malloc(chunk_bytes, MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    if (!state->lock || !state->chunk) {
        free(state->chunk);
        if (state->lock) {
            vSemaphoreDelete(state->lock);
        }
        free(state);
        return ESP_ERR_NO_MEM;
    }
    memset(state->chunk, 0, chunk_bytes);
    state->cfg.chunk_bytes = chunk_bytes;
    state->stats.sample_rate_hz = local.sample_rate_hz;

    /* M1 流式缓冲：上行累积区、下行播放队列、播放展开区；失败即整体回滚。 */
    state->uplink_bytes = uplink_bytes_for(&local);
    state->mono_acc = heap_caps_malloc(state->uplink_bytes, MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    /* 展开区留一块余量：末块补零可能越过 out_bytes。 */
    state->stereo_buf = heap_caps_malloc(state->uplink_bytes * local.channels + chunk_bytes,
                                         MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    state->play_in = heap_caps_malloc(sizeof(play_item_t), MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    state->play_out = heap_caps_malloc(sizeof(play_item_t), MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    state->playq = xQueueCreate(AUDIO_PLAY_QUEUE_DEPTH, sizeof(play_item_t));
    if (!state->mono_acc || !state->stereo_buf || !state->playq || !state->play_in ||
        !state->play_out) {
        free(state->chunk);
        free(state->mono_acc);
        free(state->stereo_buf);
        free(state->play_in);
        free(state->play_out);
        if (state->playq) {
            vQueueDelete(state->playq);
        }
        if (state->lock) {
            vSemaphoreDelete(state->lock);
        }
        free(state);
        return ESP_ERR_NO_MEM;
    }
    memset(state->mono_acc, 0, state->uplink_bytes);
    memset(state->stereo_buf, 0, state->uplink_bytes * local.channels + chunk_bytes);
    state->stats.block_bytes = chunk_bytes;
    state->stats.channels = local.channels;

    /* 半双工缓冲优先放 PSRAM；拿不到就退化到连续回环，不让整机起不来。 */
    if (local.half_duplex) {
        uint32_t frames = local.capture_ms / local.frame_ms;
        if (frames == 0) {
            frames = 1;
        }
        const uint32_t bytes = frames * chunk_bytes;
        state->loop_buf = heap_caps_malloc(bytes, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
        if (!state->loop_buf) {
            state->loop_buf = heap_caps_malloc(bytes, MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
        }
        if (state->loop_buf) {
            state->loop_bytes = bytes;
            memset(state->loop_buf, 0, bytes);
            ESP_LOGI(TAG, "half-duplex capture buffer: %u ms, %u bytes",
                     (unsigned)local.capture_ms, (unsigned)bytes);
        } else {
            ESP_LOGW(TAG, "capture buffer unavailable; falling back to continuous loopback");
        }
    }
    *out = state;
    return ESP_OK;
}

/* 音量由 volume_trim_pct 统一管理，实现在回环任务之前。 */
static void apply_volume(struct app_audio *state);

/* I2S 采样率一旦锁定就不能再改，因此这里必须在任何 codec 初始化之前调用。 */
static esp_err_t audio_hardware_init(struct app_audio *state)
{
    i2s_std_config_t i2s_config = {
        .clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(state->cfg.sample_rate_hz),
        .slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(
            state->cfg.bits_per_sample,
            state->cfg.channels == 2 ? I2S_SLOT_MODE_STEREO : I2S_SLOT_MODE_MONO),
        .gpio_cfg = {
            .mclk = BSP_AUDIO_I2S_MCLK,
            .bclk = BSP_AUDIO_I2S_SCLK,
            .ws = BSP_AUDIO_I2S_LRCLK,
            .dout = BSP_AUDIO_I2S_SDOUT,
            .din = BSP_AUDIO_I2S_DSIN,
        },
    };
    i2s_config.clk_cfg.mclk_multiple = I2S_MCLK_MULTIPLE_256;

    esp_err_t err = bsp_audio_init(&i2s_config);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "bsp_audio_init failed: %s", esp_err_to_name(err));
        return err;
    }

    state->mic = bsp_audio_codec_microphone_init();
    state->speaker = bsp_audio_codec_speaker_init();
    if (!state->mic || !state->speaker) {
        ESP_LOGE(TAG, "codec device init failed (mic=%p spk=%p)",
                 (void *)state->mic, (void *)state->speaker);
        return ESP_FAIL;
    }

    esp_codec_dev_sample_info_t info = {
        .sample_rate = state->cfg.sample_rate_hz,
        .bits_per_sample = state->cfg.bits_per_sample,
        .channel = state->cfg.channels,
        .channel_mask = 0,
    };
    err = codec_check(esp_codec_dev_open(state->mic, &info), "open microphone");
    if (err != ESP_OK) {
        return err;
    }
    err = codec_check(esp_codec_dev_open(state->speaker, &info), "open speaker");
    if (err != ESP_OK) {
        return err;
    }
    err = codec_check(esp_codec_dev_set_in_gain(state->mic, state->cfg.in_gain_db),
                      "set microphone gain");
    if (err != ESP_OK) {
        return err;
    }

    state->volume_trim_pct = 100;
    state->gate_gain = 0.0f;
    apply_volume(state);

    /* es8311 的 PA 使能会被后续 codec 配置覆盖（实测 GPIO45 仍为 0），这里兜底强制。 */
    ESP_LOGI(TAG, "pa level after codec open: %d", gpio_get_level(BSP_AUDIO_PA_CTRL));
    gpio_set_direction(BSP_AUDIO_PA_CTRL, GPIO_MODE_OUTPUT);
    gpio_set_level(BSP_AUDIO_PA_CTRL, 1);
    ESP_LOGI(TAG, "pa level forced: %d", gpio_get_level(BSP_AUDIO_PA_CTRL));

    ESP_LOGI(TAG, "audio ready: %u Hz, %u bit, %u ch, %u B/frame",
             (unsigned)state->cfg.sample_rate_hz, (unsigned)state->cfg.bits_per_sample,
             (unsigned)state->cfg.channels, (unsigned)state->cfg.chunk_bytes);
    state->hardware_ready = true;
    return ESP_OK;
}

/* -60 dBFS 及以下算静音，0 dBFS 满格；曲线单调，UI 只管画。 */
static uint8_t level_from_peak(uint16_t peak)
{
    if (peak == 0) {
        return 0;
    }
    const float dbfs = 20.0f * log10f((float)peak / AUDIO_LEVEL_FULL_SCALE);
    const float pct = (dbfs + AUDIO_LEVEL_FLOOR_DB) * 100.0f / AUDIO_LEVEL_FLOOR_DB;
    if (pct <= 0.0f) {
        return 0;
    }
    if (pct >= 100.0f) {
        return 100;
    }
    return (uint8_t)pct;
}

static uint16_t publish_level(struct app_audio *state, const uint8_t *data, uint32_t bytes)
{
    const int16_t *samples = (const int16_t *)data;
    const size_t count = bytes / sizeof(int16_t);
    uint16_t peak = 0;
    uint64_t energy = 0;
    uint32_t crossings = 0;
    for (size_t i = 0; i < count; ++i) {
        const int32_t value = samples[i] < 0 ? -(int32_t)samples[i] : samples[i];
        if ((uint16_t)value > peak) {
            peak = (uint16_t)value;
        }
        energy += (uint64_t)((int64_t)samples[i] * samples[i]);
        if (i > 0 && ((samples[i] < 0) != (samples[i - 1] < 0))) {
            crossings += 1;
        }
    }
    if (xSemaphoreTake(state->lock, 0) == pdTRUE) {
        state->stats.peak = peak;
        state->stats.level_pct = level_from_peak(peak);
        state->stats.frames += 1;
        state->stats.bytes += bytes;
        xSemaphoreGive(state->lock);
    }
    /* 每 5 秒一次：RMS 低而过零率高 = 噪声；RMS 高且过零率低 = 语音/啸叫。 */
    if (count > 1 && (state->stats.frames % AUDIO_LOG_FRAMES) == 0) {
        const uint32_t rms = (uint32_t)sqrtf((float)energy / (float)count);
        const uint32_t zcr = (uint32_t)(crossings * 100U / (uint32_t)(count - 1));
        ESP_LOGI(TAG, "mic peak=%u rms=%u zcr=%u%% s=%d,%d,%d,%d", peak, rms, zcr,
                 samples[0], samples[1], samples[2], samples[3]);
    }
    return peak;
}

static void count_read_error(struct app_audio *state)
{
    if (xSemaphoreTake(state->lock, 0) == pdTRUE) {
        state->stats.read_errors += 1;
        xSemaphoreGive(state->lock);
    }
}

/* 让面板知道现在是录还是放，回放时电平条静止才不会误判成"话筒掉了"。 */
static void set_mode(struct app_audio *state, uint8_t mode)
{
    state->stats.mode = mode;
}

/* 关键寄存器回读：DAC 是否上电/静音、PA 引脚是否拉高，一眼定位"写成功但没声"。 */
static void log_codec_state(struct app_audio *state)
{
    static const uint8_t regs[] = {0x00, 0x01, 0x02, 0x0D, 0x12, 0x13, 0x14,
                                   0x16, 0x17, 0x31, 0x32, 0x37, 0x44, 0x45};
    char line[160];
    int offset = 0;
    for (size_t i = 0; i < sizeof(regs); ++i) {
        int value = -1;
        esp_codec_dev_read_reg(state->speaker, regs[i], &value);
        offset += snprintf(line + offset, sizeof(line) - offset, "%02x=%02x ",
                           regs[i], value & 0xFF);
        if (offset >= (int)sizeof(line) - 8) {
            break;
        }
    }
    ESP_LOGI(TAG, "codec regs: %s", line);
    ESP_LOGI(TAG, "pa_pin GPIO%d level=%d", BSP_AUDIO_PA_CTRL,
             gpio_get_level(BSP_AUDIO_PA_CTRL));
}

/* 开机提示音：能在喇叭里听到就说明 DAC/PA/音量通路正常，剩下的才是回环问题。 */
static void play_self_test_tone(struct app_audio *state)
{
    const uint32_t rate = state->cfg.sample_rate_hz;
    const uint32_t ch = state->cfg.channels;
    const uint32_t total_frames = rate * 2U / 5U;           /* 400 ms */
    const uint32_t frames_per_chunk = state->cfg.chunk_bytes / (sizeof(int16_t) * ch);
    if (frames_per_chunk == 0 || total_frames == 0) {
        return;
    }
    const float fade_frames = 0.010f * (float)rate;        /* 10 ms 淡入淡出，避免爆音 */
    const float two_pi = 6.28318530718f;
    int16_t *samples = (int16_t *)state->chunk;

    for (uint32_t done = 0; done < total_frames;) {
        uint32_t n = total_frames - done;
        if (n > frames_per_chunk) {
            n = frames_per_chunk;
        }
        for (uint32_t i = 0; i < n; ++i) {
            const uint32_t pos = done + i;
            const float remain = (float)(total_frames - pos);
            float env = 1.0f;
            if ((float)pos < fade_frames) {
                env = (float)pos / fade_frames;
            } else if (remain < fade_frames) {
                env = remain / fade_frames;
            }
            const float wave = sinf(two_pi * 440.0f * (float)pos / (float)rate);
            const int16_t value = (int16_t)(wave * env * 0.25f * 32767.0f);
            for (uint32_t c = 0; c < ch; ++c) {
                samples[i * ch + c] = value;
            }
        }
        const uint32_t used = n * ch * sizeof(int16_t);
        if (used < state->cfg.chunk_bytes) {
            memset((uint8_t *)samples + used, 0, state->cfg.chunk_bytes - used);
        }
        esp_codec_dev_write(state->speaker, state->chunk, state->cfg.chunk_bytes);
        done += n;
    }
    ESP_LOGI(TAG, "self-test tone played (440 Hz, 400 ms)");
}

static void apply_volume(struct app_audio *state)
{
    const int volume = state->cfg.out_volume * state->volume_trim_pct / 100;
    if (esp_codec_dev_set_out_vol(state->speaker, volume) != ESP_CODEC_DEV_OK) {
        ESP_LOGW(TAG, "set volume %d failed", volume);
    }
}

/* 无 AEC 的回环天生会啸叫：检测到持续满幅就降音量，安静一段时间再恢复。 */
static int guard_feedback(struct app_audio *state, uint16_t peak)
{
    if (peak >= AUDIO_HOWL_PEAK) {
        state->loud_frames += 1;
        state->quiet_frames = 0;
    } else {
        state->loud_frames = 0;
        if (state->quiet_frames < AUDIO_RECOVER_FRAMES) {
            state->quiet_frames += 1;
        }
    }
    int changed = 0;
    if (state->loud_frames >= AUDIO_HOWL_FRAMES && state->volume_trim_pct > AUDIO_TRIM_MIN) {
        state->volume_trim_pct -= AUDIO_TRIM_STEP;
        if (state->volume_trim_pct < AUDIO_TRIM_MIN) {
            state->volume_trim_pct = AUDIO_TRIM_MIN;
        }
        state->loud_frames = 0;
        apply_volume(state);
        ESP_LOGW(TAG, "feedback detected, volume trimmed to %d%%", state->volume_trim_pct);
        changed = 1;
    } else if (state->quiet_frames >= AUDIO_RECOVER_FRAMES && state->volume_trim_pct < 100) {
        state->volume_trim_pct += 10;
        if (state->volume_trim_pct > 100) {
            state->volume_trim_pct = 100;
        }
        state->quiet_frames = 0;
        apply_volume(state);
        ESP_LOGI(TAG, "volume recovered to %d%%", state->volume_trim_pct);
        changed = 1;
    }
    return changed;
}

/* 噪声门：低于门限的帧平滑衰减到静音，避免把底噪放大成嘶声。 */
static void apply_gate(struct app_audio *state, uint32_t bytes, uint16_t peak)
{
    const float target = peak >= AUDIO_GATE_PEAK ? 1.0f : 0.0f;
    if (state->gate_gain < target) {
        state->gate_gain += AUDIO_GATE_SLEW;
        if (state->gate_gain > target) {
            state->gate_gain = target;
        }
    } else if (state->gate_gain > target) {
        state->gate_gain -= AUDIO_GATE_SLEW;
        if (state->gate_gain < target) {
            state->gate_gain = target;
        }
    }
    if (state->gate_gain >= 0.999f) {
        return;
    }
    int16_t *samples = (int16_t *)state->chunk;
    const size_t count = bytes / sizeof(int16_t);
    for (size_t i = 0; i < count; ++i) {
        samples[i] = (int16_t)((float)samples[i] * state->gate_gain);
    }
}

/* 定点测一段时间的峰值：用来判断 ADC 到底有没有信号、增益是否真的生效。 */
static uint16_t measure_peak(struct app_audio *state, int frames)
{
    uint16_t peak = 0;
    for (int i = 0; i < frames; ++i) {
        if (esp_codec_dev_read(state->mic, state->chunk, state->cfg.chunk_bytes) != ESP_CODEC_DEV_OK) {
            continue;
        }
        const int16_t *samples = (const int16_t *)state->chunk;
        const size_t count = state->cfg.chunk_bytes / sizeof(int16_t);
        for (size_t k = 0; k < count; ++k) {
            const int32_t value = samples[k] < 0 ? -(int32_t)samples[k] : samples[k];
            if ((uint16_t)value > peak) {
                peak = (uint16_t)value;
            }
        }
    }
    return peak;
}

/* 开机自检：逐项改变一个变量并测峰值，一次上机就能定位话筒为什么没信号。 */
static void probe_adc(struct app_audio *state)
{
    const int frames = 25;   /* 约 500 ms，五个变体共 2.5 s */

    ESP_LOGI(TAG, "probe start: SPEAK NOW for 3 seconds");
    ESP_LOGI(TAG, "probe baseline(gain18)   peak=%u", measure_peak(state, frames));
    esp_codec_dev_set_in_gain(state->mic, 0.0f);
    ESP_LOGI(TAG, "probe gain0              peak=%u", measure_peak(state, frames));
    esp_codec_dev_set_in_gain(state->mic, 42.0f);
    ESP_LOGI(TAG, "probe gain42             peak=%u", measure_peak(state, frames));
    esp_codec_dev_set_in_gain(state->mic, state->cfg.in_gain_db);

    esp_codec_dev_write_reg(state->mic, 0x44, 0x58);
    ESP_LOGI(TAG, "probe ref44=58           peak=%u", measure_peak(state, frames));
    esp_codec_dev_write_reg(state->mic, 0x44, 0x08);

    esp_codec_dev_write_reg(state->mic, 0x14, 0x1A | 0x40);
    ESP_LOGI(TAG, "probe dmic(reg14+0x40)   peak=%u", measure_peak(state, frames));
    esp_codec_dev_write_reg(state->mic, 0x14, 0x1A);

    esp_codec_dev_dump_reg(state->mic);
}

/* 软膝限幅：超过 60% 满幅后平滑压缩，避免大声时硬切出爆音。 */
static int16_t soft_clip(float value)
{
    const float limit = 32767.0f;
    const float knee = limit * 0.6f;
    const float magnitude = value < 0.0f ? -value : value;
    if (magnitude <= knee) {
        return (int16_t)value;
    }
    if (magnitude >= limit) {
        return value < 0.0f ? INT16_MIN : INT16_MAX;
    }
    const float excess = magnitude - knee;
    const float mapped = knee + excess / (1.0f + excess / (limit - knee));
    return (int16_t)(value < 0.0f ? -mapped : mapped);
}

/* 数字增益带限幅：ES8311 的 40% 音量只相当于 -26 dB，不补增益听不到自己说话。 */
static void apply_gain(const uint8_t *data, uint32_t bytes, float gain)
{
    if (gain <= 1.001f) {
        return;
    }
    int16_t *samples = (int16_t *)data;
    const size_t count = bytes / sizeof(int16_t);
    for (size_t i = 0; i < count; ++i) {
        samples[i] = soft_clip((float)samples[i] * gain);
    }
}

static bool read_chunk(struct app_audio *state, uint32_t chunk)
{
    if (esp_codec_dev_read(state->mic, state->chunk, chunk) != ESP_CODEC_DEV_OK) {
        count_read_error(state);
        vTaskDelay(pdMS_TO_TICKS(AUDIO_READ_RETRY_MS));
        return false;
    }
    return true;
}

/* 半双工：录满一段再整段播放，麦克风与喇叭不同时工作，物理上无法自激。 */
static void task_half_duplex(struct app_audio *state, uint32_t chunk)
{
    const uint32_t expect_ms = state->cfg.capture_ms;
    while (!state->stop_requested) {
        uint32_t filled = 0;
        set_mode(state, 1);
        const TickType_t began = xTaskGetTickCount();
        while (filled + chunk <= state->loop_bytes && !state->stop_requested) {
            if (!read_chunk(state, chunk)) {
                continue;
            }
            guard_feedback(state, publish_level(state, state->chunk, chunk));
            memcpy(state->loop_buf + filled, state->chunk, chunk);
            filled += chunk;
        }
        /* 读得比实时明显快 = 中途有积压，说明 DMA 溢出过、这一段有缺口。 */
        const uint32_t spent_ms = (uint32_t)(xTaskGetTickCount() - began) * portTICK_PERIOD_MS;
        if (spent_ms + 150U < expect_ms) {
            if (xSemaphoreTake(state->lock, 0) == pdTRUE) {
                state->stats.dropouts += 1;
                xSemaphoreGive(state->lock);
            }
            ESP_LOGW(TAG, "capture %ums < %ums: DMA overrun, segment has gaps",
                     (unsigned)spent_ms, (unsigned)expect_ms);
        }

        set_mode(state, 2);
        apply_gain(state->loop_buf, filled, state->cfg.playback_gain);
        for (uint32_t off = 0; off + chunk <= filled && !state->stop_requested; off += chunk) {
            esp_codec_dev_write(state->speaker, state->loop_buf + off, chunk);
        }
        /* 播放期间没有读 RX：先静默等尾音衰减，再一次性排空积压帧。 */
        vTaskDelay(pdMS_TO_TICKS(AUDIO_PLAYBACK_SETTLE_MS));
        for (int i = 0; i < AUDIO_FLUSH_CHUNKS && !state->stop_requested; ++i) {
            esp_codec_dev_read(state->mic, state->chunk, chunk);
        }
    }
    set_mode(state, 0);
}

/* 连续回环：仅用于调试，同腔设备会啸叫，靠噪声门与反馈自愈兜底。 */
static void task_continuous(struct app_audio *state, uint32_t chunk)
{
    set_mode(state, 1);
    while (!state->stop_requested) {
        if (!read_chunk(state, chunk)) {
            continue;
        }
        const uint16_t peak = publish_level(state, state->chunk, chunk);
        guard_feedback(state, peak);
        apply_gate(state, chunk, peak);
        apply_gain(state->chunk, chunk, state->cfg.playback_gain);
        if (esp_codec_dev_write(state->speaker, state->chunk, chunk) != ESP_CODEC_DEV_OK) {
            count_read_error(state);
            vTaskDelay(pdMS_TO_TICKS(AUDIO_READ_RETRY_MS));
        }
    }
    set_mode(state, 0);
}

/* 立体声 → 单声道：实测麦克风数据 L=R 重复，取每对之一即可，无需滤波。 */
static void downmix_to_mono(const uint8_t *src, uint8_t *dst, uint32_t src_bytes)
{
    const int16_t *in = (const int16_t *)src;
    int16_t *out = (int16_t *)dst;
    const uint32_t samples = src_bytes / (2U * sizeof(int16_t));
    for (uint32_t i = 0; i < samples; ++i) {
        out[i] = in[i * 2];
    }
}

/* 单声道帧展开成立体声并按 I2S 块写出；末块补零，避免残帧造成爆音。 */
static void play_one_item(struct app_audio *state, const play_item_t *item, uint32_t chunk)
{
    const uint32_t ch = state->cfg.channels;
    const uint32_t frames = item->len / sizeof(int16_t);
    const uint32_t out_bytes = frames * ch * sizeof(int16_t);
    int16_t *out = (int16_t *)state->stereo_buf;
    const int16_t *in = (const int16_t *)item->data;
    for (uint32_t i = 0; i < frames; ++i) {
        for (uint32_t c = 0; c < ch; ++c) {
            out[i * ch + c] = in[i];
        }
    }
    for (uint32_t off = 0; off < out_bytes; off += chunk) {
        uint32_t n = out_bytes - off;
        if (n > chunk) {
            n = chunk;
        }
        if (n < chunk) {
            memset(state->stereo_buf + off + n, 0, chunk - n);
        }
        if (esp_codec_dev_write(state->speaker, state->stereo_buf + off, chunk) !=
            ESP_CODEC_DEV_OK) {
            count_read_error(state);
        }
    }
}

/* 半双工门：有下行帧就停采集、播完、静默排空，再恢复采集。
 *
 * 一条句子是一串连续的 40 ms 帧。旧版每播一帧就退出循环、settle 60 ms、
 * 再 flush 2 个 chunk 的麦克风数据（40 ms），等于每 40 ms 语音里插进 100 ms
 * 静默——听感就是呲呲啦啦的断音，越长的句子越明显。现在只要还在来帧就一直
 * 播下去，连续停顿超过 AUDIO_PLAY_STREAM_IDLE_MS 才认这一句结束。 */
static void drain_playback(struct app_audio *state, uint32_t chunk)
{
    set_mode(state, 2);
    const TickType_t idle = pdMS_TO_TICKS(AUDIO_PLAY_STREAM_IDLE_MS);
    /* 起播垫帧：等队列攒到 PREBUFFER 帧再开口，最多等 PREBUFFER_MS。
     * 只等不判死，短句（"好""知道了"）凑不满也会照常播。 */
    const TickType_t pre_start = xTaskGetTickCount();
    while (!state->stop_requested &&
           uxQueueMessagesWaiting(state->playq) < AUDIO_PLAY_PREBUFFER &&
           (xTaskGetTickCount() - pre_start) < pdMS_TO_TICKS(AUDIO_PLAY_PREBUFFER_MS)) {
        vTaskDelay(pdMS_TO_TICKS(5));
    }
    while (!state->stop_requested) {
        if (xQueueReceive(state->playq, state->play_out, idle) != pdTRUE) {
            break; /* 空等超时：这一句播完了 */
        }
        play_one_item(state, state->play_out, chunk);
    }
    vTaskDelay(pdMS_TO_TICKS(AUDIO_PLAYBACK_SETTLE_MS));
    for (int i = 0; i < AUDIO_FLUSH_CHUNKS && !state->stop_requested; ++i) {
        esp_codec_dev_read(state->mic, state->chunk, chunk);
    }
    set_mode(state, 1);
}

/* M1 流式：采集 20 ms → 下混单声道 → 攒满上行帧交回调；有下行就切播放。 */
static void task_stream(struct app_audio *state, uint32_t chunk)
{
    const uint32_t mono = chunk / state->cfg.channels;
    uint32_t acc = 0;
    set_mode(state, 1);
    while (!state->stop_requested) {
        if (uxQueueMessagesWaiting(state->playq) > 0) {
            drain_playback(state, chunk);
            continue;
        }
        if (!read_chunk(state, chunk)) {
            continue;
        }
        guard_feedback(state, publish_level(state, state->chunk, chunk));
        downmix_to_mono(state->chunk, state->mono_acc + acc, chunk);
        acc += mono;
        if (acc >= state->uplink_bytes) {
            if (state->uplink) {
                state->uplink(state->uplink_ctx, state->mono_acc, state->uplink_bytes);
            }
            acc = 0;
        }
    }
    set_mode(state, 0);
}

static void audio_task(void *arg)
{
    struct app_audio *state = arg;
    const uint32_t chunk = state->cfg.chunk_bytes;
    if (state->uplink) {
        task_stream(state, chunk);
    } else if (state->loop_buf && state->loop_bytes >= chunk) {
        task_half_duplex(state, chunk);
    } else {
        task_continuous(state, chunk);
    }
    state->task = NULL;
    vTaskDelete(NULL);
}

esp_err_t app_audio_set_uplink(app_audio_handle_t h, app_audio_uplink_fn fn, void *ctx)
{
    if (!h) {
        return ESP_ERR_INVALID_ARG;
    }
    if (h->task) {
        return ESP_ERR_INVALID_STATE; /* 任务已在跑，形态不能再变 */
    }
    h->uplink = fn;
    h->uplink_ctx = ctx;
    return ESP_OK;
}

esp_err_t app_audio_write_playback(app_audio_handle_t h, const uint8_t *pcm, uint32_t bytes)
{
    if (!h || !pcm || bytes == 0 || bytes > APP_AUDIO_MAX_PLAY_BYTES) {
        return ESP_ERR_INVALID_ARG;
    }
    play_item_t *item = h->play_in; /* 约定单写者：离线喂帧只来自传输任务 */
    if (!item) {
        return ESP_ERR_INVALID_STATE;
    }
    item->len = (uint16_t)bytes;
    memcpy(item->data, pcm, bytes);
    if (xQueueSend(h->playq, item, 0) != pdTRUE) {
        if (xSemaphoreTake(h->lock, 0) == pdTRUE) {
            h->stats.play_drops += 1;
            xSemaphoreGive(h->lock);
        }
        return ESP_ERR_NO_MEM;
    }
    return ESP_OK;
}

esp_err_t app_audio_start(app_audio_handle_t h)
{
    if (!h) {
        return ESP_ERR_INVALID_ARG;
    }
    if (h->hardware_ready) {
        return ESP_OK;
    }
    const esp_err_t err = audio_hardware_init(h);
    if (err != ESP_OK) {
        h->stats.init_error = (int)err;
        return err;
    }
    h->stop_requested = false;
    log_codec_state(h);
    if (h->cfg.adc_probe) {
        probe_adc(h);
    }
    if (h->cfg.self_test_tone) {
        play_self_test_tone(h);
    }
    if (xTaskCreate(audio_task, "app_audio", AUDIO_TASK_STACK_BYTES, h,
                    AUDIO_TASK_PRIORITY, &h->task) != pdPASS) {
        h->stats.init_error = (int)ESP_ERR_NO_MEM;
        return ESP_ERR_NO_MEM;
    }
    h->stats.running = true;
    return ESP_OK;
}

esp_err_t app_audio_read_stats(app_audio_handle_t h, app_audio_stats_t *out)
{
    if (!h || !out) {
        return ESP_ERR_INVALID_ARG;
    }
    if (xSemaphoreTake(h->lock, pdMS_TO_TICKS(20)) != pdTRUE) {
        return ESP_ERR_TIMEOUT;
    }
    *out = h->stats;
    xSemaphoreGive(h->lock);
    return ESP_OK;
}

esp_err_t app_audio_destroy(app_audio_handle_t *h)
{
    if (!h || !*h) {
        return ESP_OK;
    }
    struct app_audio *state = *h;
    state->stop_requested = true;
    for (int i = 0; i < 100 && state->task; ++i) {
        vTaskDelay(pdMS_TO_TICKS(10));
    }
    if (state->task) {
        vTaskDelete(state->task);
        state->task = NULL;
    }
    if (state->mic) {
        esp_codec_dev_close(state->mic);
    }
    if (state->speaker) {
        esp_codec_dev_close(state->speaker);
    }
    free(state->chunk);
    free(state->loop_buf);
    free(state->mono_acc);
    free(state->stereo_buf);
    free(state->play_in);
    free(state->play_out);
    if (state->playq) {
        vQueueDelete(state->playq);
    }
    if (state->lock) {
        vSemaphoreDelete(state->lock);
    }
    free(state);
    *h = NULL;
    return ESP_OK;
}
