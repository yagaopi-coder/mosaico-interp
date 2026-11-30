// SPDX-License-Identifier: Apache-2.0
#include "app_audio.h"
#include "app_config.h"
#include "app_display.h"
#include "app_opus.h"
#include "app_network.h"
#include "app_session.h"
#include "app_transport.h"
#include "app_ui.h"
#include "esp_iris.h"
#include "esp_lcd_touch.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "esp_log.h"
#include "iris_ota_support.h"
#include "iris_screen_mirror.h"
#include "mbedtls/platform_util.h"
#include "nvs.h"
#include "nvs_flash.h"
#include "relay_config.h"
#include "ui_bundle.h"

#include <string.h>

#include "esp_system.h"

static const char *TAG = "mosaico_interp";

/* The composition root retains owned handles, never controller internals. */
static struct {
    esp_gsp_handle_t ui;
    app_audio_handle_t audio;
    app_ui_handle_t panel;
    app_transport_handle_t link;
    app_session_handle_t session;
    /** 上行是否走 Opus。编码器初始化成功才置位，否则一路裸 PCM。 */
    bool opus_up;
} application;

/* 上行：音频任务交出 40 ms 单声道帧，这里只入队，不做任何 IO，也**不做编码**。
 *
 * 2026-11-30：上行改走 Opus（裸 PCM 一帧 1280 B、25 帧/s 就是 32 KB/s，这个
 * 体量把产品锁死在"只能选境内机房"——实测家用宽带到香港晚高峰只剩 11 KB/s，
 * 设备 send 缓冲打满、每帧被卡 1 s，三分之二音频上不了线。Opus 24 kbps 一帧
 * 约 120 B，压十倍，跨境和手机热点都跑得动）。
 *
 * 🔴 编码本身搬到了 app_opus 自己的线程里，这里只 push 队列。原因是 coredump
 * 实测 Opus 编码链要 ~13 KB 栈，而音频任务只有 4 KB，直接编就是越界+看门狗
 * 复位（11-30 连着两次把设备顶进 recovery）。队列满时退回裸 PCM——中继两种
 * 帧类型都认，所以这 40 ms 不会丢，只是这一次传输变大。 */
static void push_uplink(void *ctx, const uint8_t *pcm, uint32_t bytes)
{
    (void)ctx;
    if (app_opus_submit(pcm, bytes)) {
        return;
    }
    app_transport_send_audio(application.link, pcm, bytes);
}

/* 编码线程的出口：把 Opus 包发出去。返回 0 成功、<0 表示链路已死。 */
static int opus_sink(const uint8_t *pkt, uint32_t bytes)
{
    return app_transport_send_audio_opus(application.link, pkt, bytes) == ESP_OK ? 0 : -1;
}

/* 下行音频：同样只投队列；播放由音频任务负责，半双工门在 app_audio 内部。 */
static void on_downlink_audio(void *ctx, const uint8_t *pcm, uint32_t bytes, uint16_t seq)
{
    (void)ctx;
    (void)seq;
    app_audio_write_playback(application.audio, pcm, bytes);
}

/* 截断到 UTF-8 码点边界：半个汉字会让 `iris logs` 在 Windows GBK 控制台上直接抛
 * UnicodeEncodeError（实测 '\ufffd' 无法编码），日志工具一崩就看不到别的了。 */
static uint32_t utf8_safe_len(const char *s, uint32_t len)
{
    uint32_t n = len;
    while (n > 0 && ((uint8_t)s[n] & 0xC0) == 0x80) {
        n--;
    }
    return n;
}

/* 下行事件：字幕落进会话层，其余事件（hello_ack / status / error）只记日志。 */
static void on_downlink_event(void *ctx, const char *json, uint32_t bytes)
{
    char brief[97];
    const uint32_t cut = utf8_safe_len(json, bytes < sizeof(brief) - 1 ? bytes : sizeof(brief) - 1);
    memcpy(brief, json, cut);
    brief[cut] = '\0';
    ESP_LOGI(TAG, "relay event (%u B): %s", (unsigned)bytes, brief);
    app_session_on_event(ctx, json, bytes);
}

/* 遥测桥：把音频统计翻成 UI 需要的数值，UI 自己负责格式化成文案。 */
static void pull_audio_telemetry(void *ctx, app_ui_telemetry_t *out)
{
    (void)ctx;
    app_audio_stats_t stats;
    if (app_audio_read_stats(application.audio, &stats) != ESP_OK) {
        out->error_code = 1;
        return;
    }
    out->audio_ok = stats.running && stats.init_error == 0;
    out->sample_rate_hz = stats.sample_rate_hz;
    out->block_bytes = stats.block_bytes;
    out->frames = stats.frames;
    out->errors = stats.read_errors;
    out->dropouts = stats.dropouts;
    out->peak = stats.peak;
    out->level_pct = stats.level_pct;
    out->mode = stats.mode;
    out->error_code = stats.init_error;

    app_transport_stats_t link;
    if (application.link && app_transport_read_stats(application.link, &link) == ESP_OK) {
        out->link = link.link;
        out->tx_frames = link.tx_frames;
        out->rtt_ms = (link.rtt_us + 500U) / 1000U;
        out->drops = link.tx_dropped + stats.play_drops;
    }

    if (application.session) {
        app_session_pair_label(application.session, out->pair_text,
                               sizeof(out->pair_text));
    }

    app_session_subtitle_t sub;
    if (application.session &&
        app_session_read_subtitle(application.session, &sub) == ESP_OK) {
        memcpy(out->sub_src, sub.src, sizeof(out->sub_src));
        memcpy(out->sub_dst, sub.dst, sizeof(out->sub_dst));
        out->sub_age_ms = sub.age_ms;
        out->sub_segments = sub.segments;
        out->thinking = sub.thinking;
    }
}

/* ---- 触摸切语言对 --------------------------------------------------
 * 屏幕右上角显示当前语言对（中/英、中/日、普/粤），点一下就切下一个。
 *
 * 为什么不建 GSP 里的按钮：GSP 是构建期烘死场景的，加交互元素要改场景 JSON 并
 * 重烘整包（21 k 字形已经要烘几分钟），而且触摸事件还要再走一遍它的派发。
 * 这里直接读触摸控制器：代价是 60 ms 一次的 I2C 轮询，好处是加语言不动场景。
 *
 * 命中区域取右上角 150×96（含标签周围留白）：480×480 的屏上这块不与字幕
 * 和电平条重叠，误触概率最低。 */
#define TOUCH_POLL_MS 60
#define TOUCH_HIT_X_MIN 300
#define TOUCH_HIT_Y_MAX 96
/* 两次切换的最小间隔。2026-11-30 真机日志里出现过两秒内 `pair -> zh:ja`
 * 紧跟 `pair -> zh:yue`：一次点击被算成两次，用户想切「中/日」却落在「普→粤」，
 * 于是他说日语时按粤语处理，听着像"日语没译成中文"。按下沿去抖挡不住这种
 * 抬起-再按下 的抖动，再加一道时间闸。 */
#define TOUCH_MIN_GAP_MS 450

static void cycle_language_pair(void)
{
    if (!application.session || !application.link) {
        return;
    }
    char next[APP_SESSION_PAIR_ID_MAX];
    if (app_session_cycle_pair(application.session, next, sizeof(next)) != ESP_OK) {
        return; /* 中继只下发了 0/1 个语言对：没什么可切的 */
    }
    char json[64];
    snprintf(json, sizeof(json), "{\"t\":\"set_pair\",\"pair\":\"%s\"}", next);
    if (app_transport_send_event(application.link, json) == ESP_OK) {
        ESP_LOGI(TAG, "pair -> %s", next);
    }
}

static void touch_task(void *arg)
{
    esp_lcd_touch_handle_t tp = arg;
    bool latched = false;
    while (true) {
        esp_lcd_touch_read_data(tp);
        uint16_t x[1] = {0};
        uint16_t y[1] = {0};
        uint8_t count = 0;
        const bool pressed =
            esp_lcd_touch_get_coordinates(tp, x, y, NULL, &count, 1) && count > 0;
        if (pressed) {
            /* 只在按下的沿触发一次：按住不放不该连续切过好几个语言对 */
            if (!latched && x[0] >= TOUCH_HIT_X_MIN && y[0] <= TOUCH_HIT_Y_MAX) {
                cycle_language_pair();
            }
            latched = true;
        } else {
            latched = false;
        }
        vTaskDelay(pdMS_TO_TICKS(TOUCH_POLL_MS));
    }
}

void app_main(void)
{
    /* WiFi 驱动的 phy 频段表是 W 级刷屏，能把日志环形缓冲冲爆（实测丢 5 KB），
     * iris logs 就只剩噪声。默认全关，只放开本工程自己的 TAG。 */
    esp_log_level_set("*", ESP_LOG_NONE);
    esp_log_level_set("mosaico_interp", ESP_LOG_INFO);
    esp_log_level_set("app_audio", ESP_LOG_INFO);
    esp_log_level_set("app_transport", ESP_LOG_INFO);

    /* 复位原因放最前面：panic=4 / 看门狗=5,6 / 欠压=8，一眼分清是代码还是供电。
     * panic 正文走 UART 不进日志环形缓冲，所以这行是 iris logs 里唯一的线索。 */
    ESP_LOGI(TAG, "reset reason=%d", (int)esp_reset_reason());

    ESP_ERROR_CHECK_WITHOUT_ABORT(esp_iris_boot_probe());
    ESP_ERROR_CHECK(nvs_flash_init());
    /* Recovery must remain reachable even when the UI bundle cannot be loaded. */
    iris_ota_support_start();

    /* 网络：主应用必须自己把 lwIP 拉起来。Vibe Mode 的 factory_network 属于恢复镜像，
     * 主应用启动时它不在场——少了这一步，socket() 会在 tcpip.c 断言复位。 */
    const esp_err_t net_err = app_network_start();
    if (net_err != ESP_OK) {
        ESP_LOGE(TAG, "Wi-Fi unavailable (%s); audio stays local", esp_err_to_name(net_err));
    }

    esp_gsp_config_t config;
    const esp_err_t err = ui_bundle_open(&config);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "GSP UI unavailable (0x%x); Recovery RPC remains active", err);
        return;
    }
    esp_gsp_esp_lcd_config_t display;
    const esp_err_t display_err = app_display_init(&display);
    if (display_err != ESP_OK) {
        ESP_LOGE(TAG, "Display unavailable (0x%x); Recovery RPC remains active", display_err);
        return;
    }
    if (display.touch) {
        /* 栈给到 3 KB：里面只调 send_event（不分配大缓冲），留余量防溢出。 */
        if (xTaskCreate(touch_task, "ui_touch", 3072, display.touch, 2, NULL) != pdPASS) {
            ESP_LOGW(TAG, "touch task unavailable; language stays on the relay default");
        }
    } else {
        ESP_LOGW(TAG, "no touch panel; pair switching only from the relay side");
    }
    ESP_ERROR_CHECK(iris_screen_mirror_init());
    ESP_ERROR_CHECK(esp_gsp_esp_lcd_start(&config, &display, &application.ui));
    ESP_ERROR_CHECK(iris_screen_mirror_attach(application.ui));

    /* 会话层先于链路建立：链路的第一个事件回调就会往里写字幕。 */
    const esp_err_t session_err = app_session_create(&application.session);
    if (session_err != ESP_OK) {
        ESP_LOGE(TAG, "Session unavailable (0x%x); subtitles stay blank", session_err);
    }

    /* M1: 打开链路 —— 上行回调必须在 app_audio_start() 之前注册。 */
    app_transport_config_t link_cfg;
    app_transport_config_default(&link_cfg);
    link_cfg.host = APP_RELAY_HOST;
    link_cfg.port = APP_RELAY_PORT;
    link_cfg.token = APP_RELAY_TOKEN;
    /* Opus 编码器先于链路初始化：hello 里的 caps.opus 要如实反映能力。
     * 失败不致命，回退裸 PCM——32 KB/s 在局域网能用，只是公网吃亏。 */
    link_cfg.opus_up = false;
    if (app_opus_init() == ESP_OK) {
        link_cfg.opus_up = true;
        application.opus_up = true;
        ESP_LOGI(TAG, "uplink codec: opus %d bps (%d ms/frame), ~%d B/s",
                 app_opus_bitrate(), APP_OPUS_FRAME_MS,
                 app_opus_bitrate() / 8);
    } else {
        ESP_LOGW(TAG, "opus unavailable, falling back to raw PCM (32 KB/s)");
    }
    const esp_err_t link_err = app_transport_create(&link_cfg, &application.link);
    if (link_err != ESP_OK) {
        ESP_LOGE(TAG, "Transport unavailable (0x%x); audio stays local", link_err);
    } else {
        /* 音频回调不看 ctx，字幕回调把它当会话句柄用。 */
        ESP_ERROR_CHECK(app_transport_set_downlink(application.link, on_downlink_audio,
                                                  on_downlink_event, application.session));
        /* 编码线程的出口要等链路建好才能注册；音频还没启动，不会漏帧。 */
        app_opus_set_sink(opus_sink);
        ESP_LOGI(TAG, "relay target %s:%u (token %s)", APP_RELAY_HOST,
                 (unsigned)APP_RELAY_PORT, APP_RELAY_TOKEN[0] ? "set" : "none");
    }

    /* 打开 codec 并把麦克风接到中继；拿不到上行就退回本地回环，至少能自测。 */
    const esp_err_t audio_err = app_audio_create(NULL, &application.audio);
    if (audio_err != ESP_OK) {
        ESP_LOGE(TAG, "Audio instance unavailable (0x%x); UI shows the fault", audio_err);
    } else {
        if (application.link) {
            ESP_ERROR_CHECK(app_audio_set_uplink(application.audio, push_uplink, NULL));
        }
        if (app_audio_start(application.audio) != ESP_OK) {
            /* 启动失败也要显示到屏上：init_error 已记录，UI 会给出错误码。 */
            ESP_LOGE(TAG, "Audio hardware unavailable; UI shows the fault");
        }
    }
    if (application.link && app_transport_start(application.link) != ESP_OK) {
        ESP_LOGE(TAG, "Transport task unavailable");
    }

    const esp_err_t ui_err = app_ui_create(application.ui, pull_audio_telemetry,
                                           application.audio, &application.panel);
    if (ui_err != ESP_OK) {
        ESP_LOGE(TAG, "UI controller unavailable (0x%x)", ui_err);
        return;
    }
    /* Everything here lives until reboot: teardown requires quiescing GSP
     * before app_ui_destroy() and app_audio_destroy(), then closing the UI. */
    ESP_LOGI(TAG, "M1 link ready");
}
