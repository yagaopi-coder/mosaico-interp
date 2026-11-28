// SPDX-License-Identifier: Apache-2.0
#include "app_network.h"

#include <string.h>

#include "app_config.h"
#include "esp_event.h"
#include "esp_log.h"
#include "esp_netif.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "esp_wifi_default.h"
#include "freertos/FreeRTOS.h"
#include "freertos/event_groups.h"
#include "freertos/semphr.h"

static const char *TAG = "app_network";

#define NET_READY_BIT            BIT0
/* 断线重连的固定退避。Wi-Fi 关联失败通常是短暂的，退避太短会刷屏，太长会拖慢恢复。 */
#define NET_RETRY_DELAY_MS       2000
/* 关联失败日志节流：前 3 次全打，之后每 10 次打一条，避免日志环形缓冲被冲掉。 */
#define NET_LOG_ALWAYS           3
#define NET_LOG_EVERY            10

typedef struct {
    SemaphoreHandle_t lock;
    EventGroupHandle_t events;
    esp_netif_t *sta;
    esp_timer_handle_t retry_timer;
    bool started;
    bool handlers_registered;
    uint32_t disconnects;
    char ip_text[16];
} app_network_state_t;

static app_network_state_t s_net = {.ip_text = "0.0.0.0"};

static void retry_timer_cb(void *arg)
{
    (void)arg;
    /* 定时器任务上下文：esp_wifi_connect() 内部只投事件，不会阻塞。 */
    const esp_err_t err = esp_wifi_connect();
    if (err != ESP_OK && err != ESP_ERR_WIFI_CONN) {
        ESP_LOGW(TAG, "reconnect rejected (0x%x)", err);
    }
}

static void wifi_event_handler(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    (void)arg;
    (void)base;

    switch (id) {
    case WIFI_EVENT_STA_START:
        ESP_LOGI(TAG, "sta started, connecting");
        (void)esp_wifi_connect();
        break;

    case WIFI_EVENT_STA_CONNECTED:
        ESP_LOGI(TAG, "associated, waiting for IP");
        break;

    case WIFI_EVENT_STA_DISCONNECTED: {
        const wifi_event_sta_disconnected_t *ev = data;
        xEventGroupClearBits(s_net.events, NET_READY_BIT);
        s_net.disconnects += 1;
        const uint32_t n = s_net.disconnects;
        if (n <= NET_LOG_ALWAYS || (n % NET_LOG_EVERY) == 0) {
            ESP_LOGW(TAG, "disconnected (reason=%d, count=%u), retrying in %d ms",
                     ev ? (int)ev->reason : -1, (unsigned)n, NET_RETRY_DELAY_MS);
        }
        if (s_net.retry_timer) {
            (void)esp_timer_stop(s_net.retry_timer);
            (void)esp_timer_start_once(s_net.retry_timer, NET_RETRY_DELAY_MS * 1000ULL);
        }
        break;
    }

    default:
        break;
    }
}

static void ip_event_handler(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    (void)arg;
    (void)base;
    if (id != IP_EVENT_STA_GOT_IP) {
        return;
    }
    const ip_event_got_ip_t *ev = data;
    esp_ip4addr_ntoa(&ev->ip_info.ip, s_net.ip_text, sizeof(s_net.ip_text));
    ESP_LOGI(TAG, "got ip %s", s_net.ip_text);
    s_net.disconnects = 0;
    xEventGroupSetBits(s_net.events, NET_READY_BIT);
}

/* 只做全局网络栈的初始化。这一步是 socket() 能用的前提：esp_netif_init() 会拉起
 * lwIP 的 tcpip 线程；没跑过它，socket() 会在 tcpip.c 的 "Invalid mbox" 上断言。 */
static esp_err_t stack_init(void)
{
    esp_err_t err = esp_netif_init();
    if (err != ESP_OK && err != ESP_ERR_INVALID_STATE) {
        return err;
    }
    /* 默认事件循环可能已被其他组件建好，重复创建返回 INVALID_STATE 属正常。 */
    err = esp_event_loop_create_default();
    if (err != ESP_OK && err != ESP_ERR_INVALID_STATE) {
        return err;
    }
    return ESP_OK;
}

static esp_err_t attach_handlers(void)
{
    if (s_net.handlers_registered) {
        return ESP_OK;
    }
    esp_err_t err = esp_event_handler_instance_register(WIFI_EVENT, ESP_EVENT_ANY_ID,
                                                       wifi_event_handler, NULL, NULL);
    if (err != ESP_OK) {
        return err;
    }
    err = esp_event_handler_instance_register(IP_EVENT, IP_EVENT_STA_GOT_IP,
                                              ip_event_handler, NULL, NULL);
    if (err != ESP_OK) {
        return err;
    }
    s_net.handlers_registered = true;
    return ESP_OK;
}

static esp_err_t sta_configure(void)
{
    s_net.sta = esp_netif_create_default_wifi_sta();
    if (!s_net.sta) {
        return ESP_ERR_NO_MEM;
    }

    wifi_init_config_t init = WIFI_INIT_CONFIG_DEFAULT();
    esp_err_t err = esp_wifi_init(&init);
    if (err != ESP_OK) {
        return err;
    }
    /* NVS 是凭据的唯一真相来源；不要让驱动再存一份，否则 Vibe Mode 改了密码这里读旧值。 */
    err = esp_wifi_set_storage(WIFI_STORAGE_RAM);
    if (err != ESP_OK) {
        return err;
    }
    err = esp_wifi_set_mode(WIFI_MODE_STA);
    if (err != ESP_OK) {
        return err;
    }

    app_config_wifi_t creds;
    err = app_config_load_wifi(&creds);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "no usable Wi-Fi credentials (%s); set them up in Vibe Mode",
                 esp_err_to_name(err));
        return err;
    }

    wifi_config_t cfg;
    memset(&cfg, 0, sizeof(cfg));
    memcpy(cfg.sta.ssid, creds.ssid, strnlen(creds.ssid, sizeof(cfg.sta.ssid)));
    memcpy(cfg.sta.password, creds.password,
           strnlen(creds.password, sizeof(cfg.sta.password)));
    cfg.sta.threshold.authmode = creds.password[0] ? WIFI_AUTH_WPA2_PSK : WIFI_AUTH_OPEN;
    cfg.sta.sae_pwe_h2e = WPA3_SAE_PWE_BOTH;
    /* 凭据已在 app_config 里校验长度，这里不再重复，用完立刻抹掉。 */
    memset(&creds, 0, sizeof(creds));

    err = esp_wifi_set_config(WIFI_IF_STA, &cfg);
    memset(&cfg, 0, sizeof(cfg));
    return err;
}

esp_err_t app_network_start(void)
{
    if (!s_net.lock) {
        s_net.lock = xSemaphoreCreateMutex();
        if (!s_net.lock) {
            return ESP_ERR_NO_MEM;
        }
    }
    if (!s_net.events) {
        s_net.events = xEventGroupCreate();
        if (!s_net.events) {
            return ESP_ERR_NO_MEM;
        }
    }

    xSemaphoreTake(s_net.lock, portMAX_DELAY);
    esp_err_t err = ESP_OK;
    if (s_net.started) {
        xSemaphoreGive(s_net.lock);
        return ESP_OK;
    }

    err = stack_init();
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "tcp/ip stack init failed (0x%x)", err);
        goto out;
    }
    err = attach_handlers();
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "event handler registration failed (0x%x)", err);
        goto out;
    }
    err = sta_configure();
    if (err != ESP_OK) {
        goto out;
    }

    {
        const esp_timer_create_args_t timer_args = {
            .callback = retry_timer_cb,
            .name = "net_retry",
        };
        err = esp_timer_create(&timer_args, &s_net.retry_timer);
        if (err != ESP_OK) {
            ESP_LOGE(TAG, "retry timer unavailable (0x%x)", err);
            goto out;
        }
    }

    err = esp_wifi_start();
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "wifi start failed (0x%x)", err);
        goto out;
    }

    /* 省电模式会引入数百毫秒的收包延迟，直接吃掉 M1 的交互预算。 */
    esp_err_t ps = esp_wifi_set_ps(WIFI_PS_NONE);
    if (ps != ESP_OK) {
        ESP_LOGW(TAG, "cannot disable power save (0x%x)", ps);
    }

    s_net.started = true;
    ESP_LOGI(TAG, "wifi sta up, dialing in background");

out:
    xSemaphoreGive(s_net.lock);
    return err;
}

esp_err_t app_network_wait_ip(uint32_t timeout_ms)
{
    if (!s_net.events) {
        return ESP_ERR_INVALID_STATE;
    }
    if (!s_net.started) {
        return ESP_ERR_INVALID_STATE;
    }
    const EventBits_t bits = xEventGroupWaitBits(s_net.events, NET_READY_BIT, pdFALSE, pdFALSE,
                                                pdMS_TO_TICKS(timeout_ms));
    return (bits & NET_READY_BIT) ? ESP_OK : ESP_ERR_TIMEOUT;
}

bool app_network_ready(void)
{
    if (!s_net.events) {
        return false;
    }
    return (xEventGroupGetBits(s_net.events) & NET_READY_BIT) != 0;
}

void app_network_ip_text(char *buf, uint32_t len)
{
    if (!buf || len == 0) {
        return;
    }
    const char *src = s_net.ip_text[0] ? s_net.ip_text : "0.0.0.0";
    uint32_t i = 0;
    for (; src[i] && i + 1 < len; ++i) {
        buf[i] = src[i];
    }
    buf[i] = '\0';
}
