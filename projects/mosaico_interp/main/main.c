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
    /* Wi-Fi 状态单独报：设备被拿到没有凭据的网段时，链路会永远停在 CONNECTING，
     * 屏上必须说出"是没网"而不是含含糊糊的"连接中"。 */
    out->net_ready = app_network_ready();

    app_transport_stats_t link;
    if (application.link && app_transport_read_stats(application.link, &link) == ESP_OK) {
        out->link = link.link;
        out->tx_frames = link.tx_frames;
        out->rtt_ms = (link.rtt_us + 500U) / 1000U;
        out->drops = link.tx_dropped + stats.play_drops;
    }

    /* 方向芯片显示的是两个独立短标签（"中文" / "法语"），所以这里交出去的是
     * "zh:fr" 这种 id，由 app_ui 自己查表拆开。以前交 display_label（"中/法"）
     * 是给单个标签用的，拆不动。 */
    if (application.session) {
        app_session_pair_id(application.session, out->pair_id,
                            sizeof(out->pair_id));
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

/* ---- 语言对切换 ----------------------------------------------------
 * 屏上的语言抽屉是 GSP 原生控件（drawer + button），触摸由 GSP 自己派发——
 * esp_gsp_esp_lcd_start() 已经把 touch 句柄交给它了。这里只接一条回调：
 * "用户在抽屉里选定了哪个语言对"，翻成 set_pair 事件发给中继。
 *
 * 2026-12-02 之前这里是 main.c 起的一个 60 ms 轮询任务，手动读触摸控制器并判断
 * 右上角热区（那时场景里没有任何交互控件）。现在 GSP 也要读同一个 touch 句柄，
 * 两边同时读会抢事件，所以轮询任务已删除。
 * 🔴 加交互控件之后就不要再手工读触摸了，否则会出现"点一下偶尔没反应"。 */
static void on_pair_selected(void *ctx, const char *pair_id)
{
    (void)ctx;
    if (!pair_id || pair_id[0] == '\0') {
        return;
    }
    /* 🔴 先在本地生效，再发事件。
     * 2026-12-02 实机踩到：以前只发 set_pair、等中继 pair_ack 才改本地 pair_idx，
     * 结果中继没连上时"点了等于没点"，屏上方向一个字都不变，用户以为界面坏了。
     * 现在本地先切（胶囊立刻变），中继连上后 ack 回来只是纠正，不会打回原样。 */
    if (application.session) {
        const esp_err_t sel = app_session_select_pair(application.session, pair_id);
        if (sel != ESP_OK) {
            ESP_LOGW(TAG, "pair %s not in table (%s)", pair_id, esp_err_to_name(sel));
        }
    }
    if (!application.link) {
        return;
    }
    char json[64];
    snprintf(json, sizeof(json), "{\"t\":\"set_pair\",\"pair\":\"%s\"}", pair_id);
    if (app_transport_send_event(application.link, json) == ESP_OK) {
        ESP_LOGI(TAG, "pair -> %s", pair_id);
    } else {
        ESP_LOGW(TAG, "pair -> %s not sent (link down); local only", pair_id);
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
    /* UI 组件的告警必须放开：GSP 的 setter 失败是**静默**的（返回非 OK 而已），
     * 上一版方向按钮一直不更新就是因为 set_text 每帧被拒而没人看得见。 */
    esp_log_level_set("app_ui", ESP_LOG_WARN);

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
    if (!display.touch) {
        ESP_LOGW(TAG, "no touch panel; language switching only from the relay side");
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
    /* 抽屉里选完方向之后往回走的唯一一条路。注册失败不影响上屏，只记日志。 */
    const esp_err_t pair_err = app_ui_set_pair_handler(application.panel,
                                                       on_pair_selected, NULL);
    if (pair_err != ESP_OK) {
        ESP_LOGW(TAG, "pair handler not registered (0x%x)", pair_err);
    }
    /* Everything here lives until reboot: teardown requires quiescing GSP
     * before app_ui_destroy() and app_audio_destroy(), then closing the UI. */
    ESP_LOGI(TAG, "M1 link ready");
}
