// SPDX-License-Identifier: Apache-2.0
#include "app_audio.h"
#include "app_config.h"
#include "app_display.h"
#include "app_network.h"
#include "app_session.h"
#include "app_transport.h"
#include "app_ui.h"
#include "esp_iris.h"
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
} application;

/* 上行：音频任务交出 40 ms 单声道帧，这里只入队，不做任何 IO。 */
static void push_uplink(void *ctx, const uint8_t *pcm, uint32_t bytes)
{
    (void)ctx;
    app_transport_send_audio(application.link, pcm, bytes);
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

    app_session_subtitle_t sub;
    if (application.session &&
        app_session_read_subtitle(application.session, &sub) == ESP_OK) {
        memcpy(out->sub_src, sub.src, sizeof(out->sub_src));
        memcpy(out->sub_dst, sub.dst, sizeof(out->sub_dst));
        out->sub_age_ms = sub.age_ms;
        out->sub_segments = sub.segments;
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
    const esp_err_t link_err = app_transport_create(&link_cfg, &application.link);
    if (link_err != ESP_OK) {
        ESP_LOGE(TAG, "Transport unavailable (0x%x); audio stays local", link_err);
    } else {
        /* 音频回调不看 ctx，字幕回调把它当会话句柄用。 */
        ESP_ERROR_CHECK(app_transport_set_downlink(application.link, on_downlink_audio,
                                                  on_downlink_event, application.session));
        ESP_LOGI(TAG, "relay target %s:%u", APP_RELAY_HOST, (unsigned)APP_RELAY_PORT);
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
