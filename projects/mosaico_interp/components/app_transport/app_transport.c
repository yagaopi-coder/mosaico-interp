// SPDX-License-Identifier: Apache-2.0

#include "app_transport.h"

#include <errno.h>
#include <fcntl.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#include "app_network.h"
#include "esp_attr.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_random.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "lwip/ip4_addr.h"
#include "lwip/netdb.h"
#include "lwip/sockets.h"

static const char *TAG = "app_transport";

#define TRANSPORT_TASK_STACK_BYTES 8192
#define TRANSPORT_TASK_PRIORITY    4

/* ---- 中继自动发现 ----
 *
 * 中继地址是**编译期常量**（relay_config.local.h），这在固定网络里没问题：
 * 家里和公司都有 SD-WAN，那个地址一直通。但设备一旦改连手机热点，
 * 网段变成 172.20.10.x（iPhone）或 192.168.x（安卓），那个地址彻底不可达，
 * 于是"Wi-Fi 连上了、屏上却一直连接中"。
 *
 * 办法：直连连续失败几次后，向局域网广播问一句，由中继单播回答自己的地址
 * （relay/relay_server.py 的 start_discovery 负责应答）。这样换任何网络
 * 都不用重刷固件。
 *
 * 触发阈值定 2 而不是 0：家里/公司直连第一次就成，绝不能为了这个多花一次广播。
 */
#define TRANSPORT_DISCOVER_AFTER_FAILS 2
#define TRANSPORT_DISCOVER_PORT        8781
#define TRANSPORT_DISCOVER_ASK         "MOSAICO?DISCOVER"
#define TRANSPORT_DISCOVER_TRIES       3
#define TRANSPORT_DISCOVER_WAIT_MS     700

/* 崩溃现场打点：panic 文本会被日志缓冲冲掉，改用 RTC 保留内存记阶段号，
 * 下次启动时打印出来，直接指出死在哪一步。 */
#define TRACE_MAGIC 0x4D31A5C3u
RTC_NOINIT_ATTR static uint32_t s_trace_magic;
RTC_NOINIT_ATTR static uint32_t s_trace_stage;

/* 阶段号含义（改代码时同步维护）：
 *  1 创建完成   2 任务启动   3 解析地址   4 建 socket   5 connect 发出
 *  6 poll 等连接 7 已连上    8 hello 入队  9 主循环     10 发送队列
 * 11 收帧       12 解析帧    13 退避等待 */
#define TRACE(stage) do { s_trace_stage = (uint32_t)(stage); } while (0)
/* 待发帧队列；ARCHITECTURE §4.5 要求 2 帧，这里给 3 帧吸收调度抖动。 */
#define TRANSPORT_TX_QUEUE_DEPTH   3
#define TRANSPORT_RX_BUFFER_BYTES  2048
/* 空闲时 poll 的超时：决定"刚入队"到"真正发出"的最坏附加延迟。 */
#define TRANSPORT_POLL_IDLE_MS     5
#define TRANSPORT_MAX_CONSECUTIVE_FAILS 3
/* 发送连续堵这么久（一次都没成功）才认死链重连。
 * 判据是"最后一次发送成功"的时间，所以瞬时拥塞不会触发；
 * 只有对端真的没了（半开连接）才会走到这里。 */
#define TRANSPORT_TX_DEAD_US       (20LL * 1000 * 1000)
/* 单帧最长允许拖多久凑齐。一帧只有 1288 B，正常情况一个 send 就完；
 * 要拖到秒级说明链路真的塞死了。见 send_all 里"绝不留下半帧"的说明。 */
#define TRANSPORT_FRAME_DEAD_US    (2000LL * 1000)
/* 拨号门：没有 IP 就绝不碰 socket()。
 * lwIP 的 tcpip 线程由 app_network 拉起；在它之前建 socket 会直接踩
 * "Invalid mbox" 断言复位（coredump 已确认）。 */
#define TRANSPORT_WAIT_IP_MS       3000
#define TRANSPORT_GATE_LOG_EVERY   10
#define TRANSPORT_RTT_SLOTS        32
#define TRANSPORT_HELLO_MAX_BYTES  192
/* 字幕事件（mt）带原文 + 译文两段文本：120 个汉字 ≈ 360 B，加上键名与耗时字段
 * 约 700 B。512 会把 dst 截在半句上，所以按 1 KB 留量。 */
#define TRANSPORT_EVENT_MAX_BYTES  1024
#define TRANSPORT_FW_VERSION       "0.1.0"

typedef struct {
    uint16_t len;
    uint8_t  data[APP_PROTO_HEADER_BYTES + APP_PROTO_MAX_PAYLOAD];
} tx_item_t;

/* 四个暂存区必须互不相同，否则并发路径会互相踩：
 * audio=音频任务、event=任意任务的 send_event、net=传输任务取队列、drop=队列满时接住被丢帧。 */
struct app_transport {
    app_transport_config_t cfg;
    /* cfg.host 指向 host_buf，而不是调用方传进来的常量：自动发现需要在运行时
     * 改写地址。host_seed / port_seed 留着编译期那份，发现失败时回退用。 */
    char host_buf[64];
    char host_seed[64];
    uint16_t port_seed;
    int sock;
    TaskHandle_t task;
    QueueHandle_t txq;
    SemaphoreHandle_t lock;   /* 保护 event_scratch / 统计 / rtt 表 */
    volatile bool stop_requested;
    bool started;

    tx_item_t *audio_scratch;
    tx_item_t *event_scratch;
    tx_item_t *net_scratch;
    tx_item_t *drop_scratch;

    uint16_t tx_seq;
    uint32_t backoff_ms;
    uint32_t consecutive_fails;
    int64_t last_tx_us;

    /* RTT：按 seq 记下发出时刻，收到同 seq 的下行帧就算一次往返。 */
    uint16_t rtt_seq[TRANSPORT_RTT_SLOTS];
    int64_t rtt_sent_us[TRANSPORT_RTT_SLOTS];
    int rtt_pos;

    uint8_t rx_buffer[TRANSPORT_RX_BUFFER_BYTES];
    uint32_t rx_len;
    char event_text[TRANSPORT_EVENT_MAX_BYTES];

    char hello_json[TRANSPORT_HELLO_MAX_BYTES];

    app_transport_audio_fn on_audio;
    app_transport_event_fn on_event;
    void *downlink_ctx;

    app_transport_stats_t stats;
};

static int64_t now_us(void)
{
    return esp_timer_get_time();
}

void app_transport_config_default(app_transport_config_t *out)
{
    if (!out) {
        return;
    }
    *out = (app_transport_config_t){
        .host = NULL,
        .port = 8780,
        .connect_timeout_ms = 5000,
        .send_timeout_ms = 1000,
        .reconnect_min_ms = 1000,
        .reconnect_max_ms = 15000,
        .keepalive_idle_ms = 30000,
        .token = NULL,
    };
}

/* 大端写入帧头；返回整帧长度。调用方保证 dst 容量足够。 */
static uint32_t encode_frame(uint8_t *dst, uint8_t type, uint8_t flags, uint16_t seq,
                             const uint8_t *payload, uint16_t len)
{
    dst[0] = APP_PROTO_MAGIC;
    dst[1] = APP_PROTO_VERSION;
    dst[2] = type;
    dst[3] = flags;
    dst[4] = (uint8_t)(len >> 8);
    dst[5] = (uint8_t)(len & 0xFF);
    dst[6] = (uint8_t)(seq >> 8);
    dst[7] = (uint8_t)(seq & 0xFF);
    if (payload && len > 0) {
        memcpy(dst + APP_PROTO_HEADER_BYTES, payload, len);
    }
    return (uint32_t)APP_PROTO_HEADER_BYTES + len;
}

static tx_item_t *alloc_item(void)
{
    return heap_caps_malloc(sizeof(tx_item_t), MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
}

esp_err_t app_transport_create(const app_transport_config_t *cfg, app_transport_handle_t *out)
{
    if (!out || !cfg || !cfg->host || cfg->port == 0) {
        return ESP_ERR_INVALID_ARG;
    }
    *out = NULL;

    struct app_transport *h = calloc(1, sizeof(*h));
    if (!h) {
        return ESP_ERR_NO_MEM;
    }
    h->cfg = *cfg;
    /* 复制一份地址，后面自动发现要改写它（cfg.host 从此指向 h->host_buf）。 */
    snprintf(h->host_seed, sizeof(h->host_seed), "%s", cfg->host);
    snprintf(h->host_buf, sizeof(h->host_buf), "%s", cfg->host);
    h->port_seed = cfg->port;
    h->cfg.host = h->host_buf;
    if (h->cfg.connect_timeout_ms == 0) {
        h->cfg.connect_timeout_ms = 5000;
    }
    if (h->cfg.send_timeout_ms == 0) {
        h->cfg.send_timeout_ms = 1000;
    }
    if (h->cfg.reconnect_min_ms == 0) {
        h->cfg.reconnect_min_ms = 1000;
    }
    if (h->cfg.reconnect_max_ms < h->cfg.reconnect_min_ms) {
        h->cfg.reconnect_max_ms = h->cfg.reconnect_min_ms;
    }
    if (h->cfg.keepalive_idle_ms == 0) {
        h->cfg.keepalive_idle_ms = 30000;
    }
    h->sock = -1;
    h->backoff_ms = h->cfg.reconnect_min_ms;

    if (s_trace_magic == TRACE_MAGIC && s_trace_stage != 0) {
        ESP_LOGE(TAG, "previous transport run died at stage %u", (unsigned)s_trace_stage);
    }
    s_trace_magic = TRACE_MAGIC;
    s_trace_stage = 1;

    h->lock = xSemaphoreCreateMutex();
    h->txq = xQueueCreate(TRANSPORT_TX_QUEUE_DEPTH, sizeof(tx_item_t));
    h->audio_scratch = alloc_item();
    h->event_scratch = alloc_item();
    h->net_scratch = alloc_item();
    h->drop_scratch = alloc_item();
    if (!h->lock || !h->txq || !h->audio_scratch || !h->event_scratch || !h->net_scratch ||
        !h->drop_scratch) {
        ESP_LOGE(TAG, "out of memory allocating transport state");
        if (h->lock) {
            vSemaphoreDelete(h->lock);
        }
        if (h->txq) {
            vQueueDelete(h->txq);
        }
        free(h->audio_scratch);
        free(h->event_scratch);
        free(h->net_scratch);
        free(h->drop_scratch);
        free(h);
        return ESP_ERR_NO_MEM;
    }

    /* 口令随首帧 hello 一起走。留出 64 字节给 token（32 位十六进制是常规长度），
     * 加上原有字段仍在 192 以内，但别再往里塞东西——超了 snprintf 会静默截断，
     * hello 变半截 JSON，中继那边只会当坏帧，表现是"连上了又立刻掉"。 */
    if (h->cfg.token && h->cfg.token[0]) {
        snprintf(h->hello_json, sizeof(h->hello_json),
                 "{\"t\":\"hello\",\"proto\":%d,\"fw\":\"%s\",\"lang\":[\"zh\",\"en\",\"ja\"],"
                 "\"caps\":{\"opus\":%s,\"aec\":false},\"tok\":\"%s\"}",
                 APP_PROTO_VERSION, TRANSPORT_FW_VERSION,
                 h->cfg.opus_up ? "true" : "false", h->cfg.token);
    } else {
        snprintf(h->hello_json, sizeof(h->hello_json),
                 "{\"t\":\"hello\",\"proto\":%d,\"fw\":\"%s\",\"lang\":[\"zh\",\"en\",\"ja\"],"
                 "\"caps\":{\"opus\":%s,\"aec\":false}}",
                 APP_PROTO_VERSION, TRANSPORT_FW_VERSION,
                 h->cfg.opus_up ? "true" : "false");
    }

    *out = h;
    return ESP_OK;
}

esp_err_t app_transport_set_downlink(app_transport_handle_t h, app_transport_audio_fn audio,
                                     app_transport_event_fn event, void *ctx)
{
    if (!h) {
        return ESP_ERR_INVALID_ARG;
    }
    if (h->started) {
        return ESP_ERR_INVALID_STATE;
    }
    h->on_audio = audio;
    h->on_event = event;
    h->downlink_ctx = ctx;
    return ESP_OK;
}

/* ---- 统计（拿不到锁就跳过，绝不阻塞调用方） ---- */

static void bump_tx(struct app_transport *h, uint32_t bytes)
{
    if (xSemaphoreTake(h->lock, 0) == pdTRUE) {
        h->stats.tx_frames += 1;
        h->stats.tx_bytes += bytes;
        xSemaphoreGive(h->lock);
    }
}

static void bump_rx_bytes(struct app_transport *h, uint32_t bytes)
{
    if (xSemaphoreTake(h->lock, 0) == pdTRUE) {
        h->stats.rx_frames += 1;
        h->stats.rx_bytes += bytes;
        xSemaphoreGive(h->lock);
    }
}

static void bump_dropped(struct app_transport *h)
{
    if (xSemaphoreTake(h->lock, 0) == pdTRUE) {
        h->stats.tx_dropped += 1;
        xSemaphoreGive(h->lock);
    }
}

static void bump_bad(struct app_transport *h)
{
    if (xSemaphoreTake(h->lock, 0) == pdTRUE) {
        h->stats.bad_frames += 1;
        xSemaphoreGive(h->lock);
    }
}

static void set_link(struct app_transport *h, app_transport_link_t link)
{
    if (xSemaphoreTake(h->lock, 0) == pdTRUE) {
        h->stats.connected = (link == APP_TRANSPORT_LINK_UP);
        h->stats.link = (uint8_t)link;
        xSemaphoreGive(h->lock);
    }
}

/* 队列满：丢最旧、给新帧置 DROPPED 标志（§4.5），再压入。 */
static void enqueue_frame(struct app_transport *h, tx_item_t *item)
{
    if (xQueueSend(h->txq, item, 0) == pdTRUE) {
        return;
    }
    if (xQueueReceive(h->txq, h->drop_scratch, 0) != pdTRUE) {
        bump_dropped(h);
        return;
    }
    bump_dropped(h);
    item->data[3] |= APP_PROTO_FLAG_DROPPED;
    if (xQueueSend(h->txq, item, 0) != pdTRUE) {
        bump_dropped(h);
    }
}

esp_err_t app_transport_send_audio(app_transport_handle_t h, const uint8_t *pcm, uint32_t bytes)
{
    if (!h || !pcm || bytes == 0 || bytes > APP_PROTO_MAX_PAYLOAD) {
        return ESP_ERR_INVALID_ARG;
    }
    tx_item_t *item = h->audio_scratch; /* 音频任务独占，无需加锁 */
    const uint16_t seq = h->tx_seq++;
    item->len = (uint16_t)encode_frame(item->data, APP_PROTO_TYPE_AUDIO_UP, 0, seq, pcm,
                                       (uint16_t)bytes);
    enqueue_frame(h, item);
    return ESP_OK;
}

esp_err_t app_transport_send_audio_opus(app_transport_handle_t h, const uint8_t *pkt, uint32_t bytes)
{
    if (!h || !pkt || bytes == 0 || bytes > APP_PROTO_MAX_PAYLOAD) {
        return ESP_ERR_INVALID_ARG;
    }
    tx_item_t *item = h->audio_scratch; /* 音频任务独占，无需加锁 */
    const uint16_t seq = h->tx_seq++;
    item->len = (uint16_t)encode_frame(item->data, APP_PROTO_TYPE_AUDIO_UP_OPUS, 0, seq,
                                       pkt, (uint16_t)bytes);
    enqueue_frame(h, item);
    return ESP_OK;
}

esp_err_t app_transport_send_event(app_transport_handle_t h, const char *json)
{
    if (!h || !json) {
        return ESP_ERR_INVALID_ARG;
    }
    const size_t len = strlen(json);
    if (len == 0 || len > APP_PROTO_MAX_PAYLOAD) {
        return ESP_ERR_INVALID_ARG;
    }
    if (xSemaphoreTake(h->lock, pdMS_TO_TICKS(50)) != pdTRUE) {
        return ESP_ERR_TIMEOUT;
    }
    tx_item_t *item = h->event_scratch;
    item->len = (uint16_t)encode_frame(item->data, APP_PROTO_TYPE_EVENT, 0, 0,
                                       (const uint8_t *)json, (uint16_t)len);
    enqueue_frame(h, item);
    xSemaphoreGive(h->lock);
    return ESP_OK;
}

/* ---- socket ---- */

/* 广播问一句"中继在哪"，把应答里的地址写进 host_buf。
 *
 * 返回 true 表示拿到新地址；false 表示没人应答，此时**回退到编译期地址**——
 * 老版本中继不答广播，不能让设备因此连不上。
 *
 * 只在直连连续失败 TRANSPORT_DISCOVER_AFTER_FAILS 次之后调用，所以正常网络下
 * 这段代码一行都不会执行。
 */
static bool discover_relay(struct app_transport *h)
{
    const int sock = socket(AF_INET, SOCK_DGRAM, 0);
    if (sock < 0) {
        return false;
    }
    const int on = 1;
    (void)setsockopt(sock, SOL_SOCKET, SO_BROADCAST, &on, sizeof(on));

    struct sockaddr_in dst;
    memset(&dst, 0, sizeof(dst));
    dst.sin_family = AF_INET;
    dst.sin_port = htons(TRANSPORT_DISCOVER_PORT);
    dst.sin_addr.s_addr = htonl(INADDR_BROADCAST);

    bool found = false;
    for (int i = 0; i < TRANSPORT_DISCOVER_TRIES && !found; ++i) {
        if (sendto(sock, TRANSPORT_DISCOVER_ASK, strlen(TRANSPORT_DISCOVER_ASK), 0,
                   (struct sockaddr *)&dst, sizeof(dst)) < 0) {
            ESP_LOGW(TAG, "discover broadcast failed (errno=%d)", errno);
            break;
        }
        struct pollfd pfd = {.fd = sock, .events = POLLIN, .revents = 0};
        if (poll(&pfd, 1, TRANSPORT_DISCOVER_WAIT_MS) <= 0) {
            continue;
        }
        char buf[64];
        const int n = recv(sock, buf, sizeof(buf) - 1, 0);
        if (n <= 0) {
            continue;
        }
        buf[n] = '\0';
        /* 应答格式 MOSAICO!<ip>:<port>，见 relay/relay_server.py start_discovery。 */
        if (strncmp(buf, "MOSAICO!", 8) != 0) {
            continue;
        }
        char *ip = buf + 8;
        char *colon = strrchr(ip, ':');
        if (!colon) {
            continue;
        }
        *colon = '\0';
        const long port = strtol(colon + 1, NULL, 10);
        const size_t len = strlen(ip);
        if (len == 0 || len >= sizeof(h->host_buf) || port <= 0 || port > 65535) {
            continue;
        }
        memcpy(h->host_buf, ip, len + 1);
        h->cfg.port = (uint16_t)port;
        found = true;
        ESP_LOGW(TAG, "relay discovered at %s:%ld (was %s:%u)", ip, port,
                 h->host_seed, (unsigned)h->port_seed);
    }
    close(sock);

    if (!found && (strcmp(h->host_buf, h->host_seed) != 0 || h->cfg.port != h->port_seed)) {
        snprintf(h->host_buf, sizeof(h->host_buf), "%s", h->host_seed);
        h->cfg.port = h->port_seed;
        ESP_LOGW(TAG, "no relay answered discovery, back to %s:%u", h->host_buf,
                 (unsigned)h->port_seed);
    }
    return found;
}

static void close_socket(struct app_transport *h)
{
    if (h->sock >= 0) {
        close(h->sock);
        h->sock = -1;
    }
    h->rx_len = 0;
}

/* 非阻塞 connect + poll 等可写，超时按配置，绝不无限等。
 * 点分十进制直接算地址，绕开 DNS：设备刚上电、netif 还没有 IP 时解析会失败。 */
static esp_err_t connect_socket(struct app_transport *h)
{
    TRACE(3);
    struct sockaddr_in target;
    memset(&target, 0, sizeof(target));
    target.sin_family = AF_INET;
    target.sin_port = htons(h->cfg.port);

    ip4_addr_t numeric;
    const bool is_numeric = ip4addr_aton(h->cfg.host, &numeric) != 0;
    struct addrinfo *resolved = NULL;

    if (is_numeric) {
        target.sin_addr.s_addr = numeric.addr;
    } else {
        struct addrinfo hints;
        memset(&hints, 0, sizeof(hints));
        hints.ai_family = AF_INET;
        hints.ai_socktype = SOCK_STREAM;
        char port_text[8];
        snprintf(port_text, sizeof(port_text), "%u", (unsigned)h->cfg.port);
        if (getaddrinfo(h->cfg.host, port_text, &hints, &resolved) != 0 || !resolved) {
            ESP_LOGW(TAG, "resolve %s failed", h->cfg.host);
            return ESP_ERR_NOT_FOUND;
        }
        if (resolved->ai_addrlen < sizeof(target)) {
            freeaddrinfo(resolved);
            return ESP_ERR_INVALID_ARG;
        }
        memcpy(&target, resolved->ai_addr, sizeof(target));
        freeaddrinfo(resolved);
    }

    TRACE(41);
    const int sock = socket(AF_INET, SOCK_STREAM, 0);
    if (sock < 0) {
        ESP_LOGW(TAG, "socket() failed (errno=%d)", errno);
        return ESP_FAIL;
    }
    TRACE(42);
    const int flags = fcntl(sock, F_GETFL, 0);
    TRACE(43);
    fcntl(sock, F_SETFL, flags | O_NONBLOCK);

    TRACE(5);
    const int err = connect(sock, (struct sockaddr *)&target, sizeof(target));
    if (err != 0 && errno != EINPROGRESS) {
        ESP_LOGW(TAG, "connect() failed (errno=%d)", errno);
        close(sock);
        return ESP_FAIL;
    }

    TRACE(6);
    struct pollfd pfd = {.fd = sock, .events = POLLOUT, .revents = 0};
    const int ready = poll(&pfd, 1, (int)h->cfg.connect_timeout_ms);
    int so_error = 0;
    socklen_t so_len = sizeof(so_error);
    if (ready <= 0 || getsockopt(sock, SOL_SOCKET, SO_ERROR, &so_error, &so_len) != 0 ||
        so_error != 0) {
        close(sock);
        return ESP_FAIL;
    }

    fcntl(sock, F_SETFL, flags); /* 回阻塞模式，用 SO_SNDTIMEO 控发送超时 */
    struct timeval tv = {
        .tv_sec = (time_t)(h->cfg.send_timeout_ms / 1000),
        .tv_usec = (suseconds_t)((h->cfg.send_timeout_ms % 1000) * 1000),
    };
    setsockopt(sock, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));
    const int nodelay = 1;
    setsockopt(sock, IPPROTO_TCP, TCP_NODELAY, &nodelay, sizeof(nodelay));
    h->sock = sock;
    TRACE(7);
    return ESP_OK;
}

/* 返回 1 = 发完；-1 = socket 已死 / 帧已残缺必须重连。
 *
 * 🔴 这里只允许两种结果：**整帧发出去，或者判死链重连**。绝对不能"发一半就走"。
 *
 * 原来的写法在 EAGAIN 时直接 `return 0`，注释还写着"只丢这一帧，连接留着"——
 * 这是错的：`send` 可能只送出去一部分（1288 B 里送进 700 B 就满了），剩下的
 * 那 588 B 一丢，对端收到的就是半个帧头 + 半截音频，后续所有字节都错位，
 * 解析器只能一直找 magic 重新同步，**整条上行流被污染**。中继侧的 bad 计数
 * 就是这件事的痕迹（2026-11-30 实测 bad=1）。
 *
 * 更要命的是它污染的不是一帧而是几个帧周期：重连之后设备要重新 hello、重新
 * 等首帧，用户听到的就是一段空白。既然半帧已经把流废掉了，就不如老老实实
 * 承认连接不可用——判死链、重连，从干净的状态开始。
 *
 * 拖到 TRANSPORT_FRAME_DEAD_US 还没凑齐，说明链路已经塞死到一个帧都过不去，
 * 这时候继续等只是把麦克风一直堵着，同样该断。
 */
static int send_all(struct app_transport *h, const uint8_t *data, uint32_t len)
{
    uint32_t sent = 0;
    const int64_t deadline = now_us() + (int64_t)TRANSPORT_FRAME_DEAD_US;
    while (sent < len) {
        const int n = send(h->sock, data + sent, len - sent, 0);
        if (n > 0) {
            sent += (uint32_t)n;
            continue;
        }
        if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK || errno == EINTR)) {
            if (now_us() >= deadline) {
                h->stats.tx_stalls += 1;
                ESP_LOGW(TAG, "send stuck with %u/%u bytes left, dropping link",
                         (unsigned)(len - sent), (unsigned)len);
                return -1;
            }
            /* 等发送缓冲腾出位置再接着填同一帧，绝不换下一帧。
             * 20 ms 一片：既不会白烧 CPU，也不会让拥塞时的等待变成
             * 一次 1 s 的 SO_SNDTIMEO 阻塞。 */
            struct pollfd p = {.fd = h->sock, .events = POLLOUT, .revents = 0};
            (void)poll(&p, 1, 20);
            continue;
        }
        ESP_LOGW(TAG, "send failed (%d, errno=%d)", n, errno);
        return -1;
    }
    h->last_tx_us = now_us();
    return 1;
}

static void remember_rtt(struct app_transport *h, uint16_t seq)
{
    h->rtt_seq[h->rtt_pos] = seq;
    h->rtt_sent_us[h->rtt_pos] = now_us();
    h->rtt_pos = (h->rtt_pos + 1) % TRANSPORT_RTT_SLOTS;
}

static void match_rtt(struct app_transport *h, uint16_t seq)
{
    for (int i = 0; i < TRANSPORT_RTT_SLOTS; ++i) {
        if (h->rtt_sent_us[i] == 0 || (uint16_t)h->rtt_seq[i] != seq) {
            continue;
        }
        const int64_t rtt = now_us() - h->rtt_sent_us[i];
        h->rtt_sent_us[i] = 0;
        if (rtt > 0 && xSemaphoreTake(h->lock, 0) == pdTRUE) {
            h->stats.rtt_us = (uint32_t)rtt;
            xSemaphoreGive(h->lock);
        }
        return;
    }
}

/* 尽量多取帧发走；返回 1 = 全发完，0 = 链路在堵（连接留着），-1 = socket 已死。 */
static int flush_tx_queue(struct app_transport *h)
{
    tx_item_t *item = h->net_scratch; /* 传输任务独占 */
    while (xQueueReceive(h->txq, item, 0) == pdTRUE) {
        const uint8_t type = item->data[2];
        const uint16_t seq = (uint16_t)((item->data[6] << 8) | item->data[7]);
        if (type == APP_PROTO_TYPE_AUDIO_UP) {
            remember_rtt(h, seq);
        }
        const int rc = send_all(h, item->data, item->len);
        if (rc <= 0) {
            /* send_all 现在只有"整帧发出"和"判死链"两种结果，不再存在
             * "半帧丢弃"这种状态，所以这里不需要记 dropped；连接马上会被
             * 拆掉，队列里剩下的帧跟着作废。 */
            return rc;
        }
        bump_tx(h, item->len);
    }
    return 1;
}

static void dispatch_frame(struct app_transport *h, uint8_t type, uint16_t seq,
                           const uint8_t *payload, uint16_t len)
{
    switch (type) {
    case APP_PROTO_TYPE_AUDIO_DOWN_PCM:
    case APP_PROTO_TYPE_AUDIO_DOWN_STREAM:
        match_rtt(h, seq);
        if (h->on_audio) {
            h->on_audio(h->downlink_ctx, payload, len, seq);
        }
        break;
    case APP_PROTO_TYPE_EVENT: {
        if (!h->on_event) {
            break;
        }
        /* 事件回调要求 NUL 结尾：拷到独立缓冲，避免写坏后面的帧头。 */
        uint32_t copy = len < sizeof(h->event_text) - 1 ? len : sizeof(h->event_text) - 1;
        memcpy(h->event_text, payload, copy);
        h->event_text[copy] = '\0';
        h->on_event(h->downlink_ctx, h->event_text, copy);
        break;
    }
    case APP_PROTO_TYPE_METRICS:
        break;
    default:
        ESP_LOGW(TAG, "unknown frame type 0x%02x", type);
        break;
    }
}

/* 半包/粘包：凑够一帧才消费；帧头非法时向后找 magic 重新同步。 */
static void parse_rx(struct app_transport *h)
{
    uint32_t consumed = 0;
    while (h->rx_len - consumed >= APP_PROTO_HEADER_BYTES) {
        const uint8_t *p = h->rx_buffer + consumed;
        const uint16_t plen = (uint16_t)((p[4] << 8) | p[5]);
        if (p[0] != APP_PROTO_MAGIC || p[1] != APP_PROTO_VERSION ||
            plen > APP_PROTO_MAX_PAYLOAD) {
            bump_bad(h);
            uint32_t resync = 1;
            while (resync < h->rx_len - consumed &&
                   h->rx_buffer[consumed + resync] != APP_PROTO_MAGIC) {
                ++resync;
            }
            consumed += resync;
            continue;
        }
        const uint32_t frame_len = (uint32_t)APP_PROTO_HEADER_BYTES + plen;
        if (h->rx_len - consumed < frame_len) {
            break;
        }
        const uint16_t seq = (uint16_t)((p[6] << 8) | p[7]);
        const uint8_t type = p[2];
        dispatch_frame(h, type, seq, p + APP_PROTO_HEADER_BYTES, plen);
        bump_rx_bytes(h, frame_len);
        consumed += frame_len;
    }
    if (consumed > 0) {
        memmove(h->rx_buffer, h->rx_buffer + consumed, h->rx_len - consumed);
        h->rx_len -= consumed;
    }
}

static void backoff_wait(struct app_transport *h)
{
    uint32_t wait_ms = h->backoff_ms;
    const uint32_t jitter = esp_random() % (wait_ms / 5 + 1);
    wait_ms = (esp_random() & 1) ? wait_ms + jitter : wait_ms - jitter / 2;

    if (h->consecutive_fails >= TRANSPORT_MAX_CONSECUTIVE_FAILS) {
        set_link(h, APP_TRANSPORT_LINK_FAULT);
    }
    ESP_LOGW(TAG, "reconnecting in %ums (fails=%u)", (unsigned)wait_ms,
             (unsigned)h->consecutive_fails);

    const uint32_t step_ms = 100;
    for (uint32_t waited = 0; waited < wait_ms && !h->stop_requested; waited += step_ms) {
        vTaskDelay(pdMS_TO_TICKS(step_ms));
    }
    h->backoff_ms = h->backoff_ms * 2;
    if (h->backoff_ms > h->cfg.reconnect_max_ms) {
        h->backoff_ms = h->cfg.reconnect_max_ms;
    }
}

static void drop_link(struct app_transport *h)
{
    close_socket(h);
    set_link(h, APP_TRANSPORT_LINK_DOWN);
    h->consecutive_fails += 1;
    backoff_wait(h);
}

static void net_task(void *arg)
{
    struct app_transport *h = arg;
    TRACE(2);

    uint32_t gate_waits = 0;

    while (!h->stop_requested) {
        if (h->sock < 0) {
            /* 有地址才拨；没有就等，绝不在 lwIP 未就绪时建 socket。 */
            if (!app_network_ready() && app_network_wait_ip(TRANSPORT_WAIT_IP_MS) != ESP_OK) {
                gate_waits += 1;
                if (gate_waits <= TRANSPORT_GATE_LOG_EVERY ||
                    (gate_waits % TRANSPORT_GATE_LOG_EVERY) == 0) {
                    ESP_LOGW(TAG, "no IPv4 address yet, holding off the dial (waits=%u)",
                             (unsigned)gate_waits);
                }
                continue;
            }
            gate_waits = 0;
            /* 连不上编译期地址，就先问问局域网里谁在当中继（手机热点这种换网段
             * 的场合，编译期地址一定不通）。正常网络下 fails 到不了这里。 */
            if (h->consecutive_fails >= TRANSPORT_DISCOVER_AFTER_FAILS) {
                (void)discover_relay(h);
            }
            set_link(h, APP_TRANSPORT_LINK_CONNECTING);
            if (connect_socket(h) != ESP_OK) {
                h->consecutive_fails += 1;
                backoff_wait(h);
                continue;
            }
            if (xSemaphoreTake(h->lock, portMAX_DELAY) == pdTRUE) {
                h->stats.reconnects += 1;
                xSemaphoreGive(h->lock);
            }
            h->consecutive_fails = 0;
            h->backoff_ms = h->cfg.reconnect_min_ms;
            set_link(h, APP_TRANSPORT_LINK_UP);
            ESP_LOGI(TAG, "connected to %s:%u", h->cfg.host, (unsigned)h->cfg.port);
            (void)app_transport_send_event(h, h->hello_json); /* §4.3 首帧 hello */
        }

        const bool has_tx = uxQueueMessagesWaiting(h->txq) > 0;
        TRACE(9);
        struct pollfd pfd = {.fd = h->sock, .events = POLLIN, .revents = 0};
        const int ready = poll(&pfd, 1, has_tx ? 0 : TRANSPORT_POLL_IDLE_MS);
        if (ready < 0) {
            ESP_LOGW(TAG, "poll failed");
            drop_link(h);
            continue;
        }

        TRACE(10);
        const int tx_rc = flush_tx_queue(h);
        if (tx_rc < 0) {
            drop_link(h);
            continue;
        }
        if (tx_rc == 0 &&
            now_us() - h->last_tx_us > (int64_t)TRANSPORT_TX_DEAD_US) {
            /* 一直在堵、而且已经连续很久一帧都没发出去：这才算真死链。 */
            ESP_LOGW(TAG, "tx stalled >%ds with nothing sent, dropping link",
                     (int)(TRANSPORT_TX_DEAD_US / 1000000));
            drop_link(h);
            continue;
        }

        if (ready > 0 && (pfd.revents & POLLIN)) {
            TRACE(11);
            if (h->rx_len >= sizeof(h->rx_buffer)) {
                h->rx_len = 0; /* 撑满说明对面在灌垃圾，丢弃重新同步 */
                bump_bad(h);
            }
            const int n = recv(h->sock, h->rx_buffer + h->rx_len,
                               sizeof(h->rx_buffer) - h->rx_len, 0);
            if (n <= 0) {
                ESP_LOGW(TAG, "connection closed (%d)", n);
                drop_link(h);
                continue;
            }
            h->rx_len += (uint32_t)n;
            TRACE(12);
            parse_rx(h);
        }

        /* 空闲保活：§4.5 要求 30 s 补一次 hello。 */
        if (now_us() - h->last_tx_us > (int64_t)h->cfg.keepalive_idle_ms * 1000) {
            (void)app_transport_send_event(h, h->hello_json);
        }
    }

    close_socket(h);
    set_link(h, APP_TRANSPORT_LINK_DOWN);
    h->task = NULL;
    vTaskDelete(NULL);
}

esp_err_t app_transport_start(app_transport_handle_t h)
{
    if (!h) {
        return ESP_ERR_INVALID_ARG;
    }
    if (h->started) {
        return ESP_OK;
    }
    h->last_tx_us = now_us();
    if (xTaskCreate(net_task, "app_transport", TRANSPORT_TASK_STACK_BYTES, h,
                    TRANSPORT_TASK_PRIORITY, &h->task) != pdPASS) {
        return ESP_ERR_NO_MEM;
    }
    h->started = true;
    return ESP_OK;
}

esp_err_t app_transport_read_stats(app_transport_handle_t h, app_transport_stats_t *out)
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

esp_err_t app_transport_destroy(app_transport_handle_t *h)
{
    if (!h) {
        return ESP_ERR_INVALID_ARG;
    }
    struct app_transport *state = *h;
    if (!state) {
        return ESP_OK;
    }
    state->stop_requested = true;
    for (int waited = 0; waited < 10 && state->task; ++waited) {
        vTaskDelay(pdMS_TO_TICKS(100));
    }
    if (state->task) {
        vTaskDelete(state->task); /* 兜底：任务不响应停止信号时强删 */
        state->task = NULL;
    }
    close_socket(state);
    if (state->lock) {
        vSemaphoreDelete(state->lock);
    }
    if (state->txq) {
        vQueueDelete(state->txq);
    }
    free(state->audio_scratch);
    free(state->event_scratch);
    free(state->net_scratch);
    free(state->drop_scratch);
    free(state);
    *h = NULL;
    return ESP_OK;
}
