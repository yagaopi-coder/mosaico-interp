// SPDX-License-Identifier: Apache-2.0
#pragma once

#include <stdbool.h>
#include <stdint.h>

#include "esp_err.h"

/** 帧协议 v1 常量（见 docs/ARCHITECTURE.md §4）。 */
#define APP_PROTO_MAGIC        0x4D
#define APP_PROTO_VERSION      1
#define APP_PROTO_HEADER_BYTES 8
#define APP_PROTO_MAX_PAYLOAD  1400

/** 帧标志位。 */
#define APP_PROTO_FLAG_KEYFRAME      0x01
#define APP_PROTO_FLAG_SEGMENT_START 0x02
#define APP_PROTO_FLAG_SEGMENT_END   0x04
#define APP_PROTO_FLAG_DROPPED       0x08

/** 帧类型（§4.2），与中继侧保持同一套编号。 */
typedef enum {
    APP_PROTO_TYPE_AUDIO_UP = 0x01,
    APP_PROTO_TYPE_AUDIO_DOWN_PCM = 0x02,
    APP_PROTO_TYPE_AUDIO_DOWN_STREAM = 0x03,
    /** 上行 Opus 包（每个载荷是一个完整 Opus 包，40 ms / 16 kHz 单声道）。
     *  和 0x01 的区别只有编码：0x01 是裸 PCM 1280 B，0x04 是 Opus 约
     *  120 B。中继两种都认，所以老固件不会因为这条改动静默失效。 */
    APP_PROTO_TYPE_AUDIO_UP_OPUS = 0x04,
    APP_PROTO_TYPE_EVENT = 0x10,
    APP_PROTO_TYPE_METRICS = 0x11,
} app_proto_type_t;

/** 链路状态；FAULT 表示连续失败已超阈值，仍在按最大退避重试。 */
typedef enum {
    APP_TRANSPORT_LINK_DOWN = 0,
    APP_TRANSPORT_LINK_CONNECTING = 1,
    APP_TRANSPORT_LINK_UP = 2,
    APP_TRANSPORT_LINK_FAULT = 3,
} app_transport_link_t;

/** 连接参数；host 指向调用方持有的常量字符串，句柄不复制。 */
typedef struct {
    const char *host;            /**< 中继地址，不能为 NULL */
    uint16_t port;               /**< 1..65535 */
    uint32_t connect_timeout_ms; /**< 连接超时，默认 5000 */
    uint32_t send_timeout_ms;    /**< 单次发送超时，默认 1000 */
    uint32_t reconnect_min_ms;   /**< 退避起点，默认 1000 */
    uint32_t reconnect_max_ms;   /**< 退避上限，默认 15000 */
    uint32_t keepalive_idle_ms;  /**< 空闲多久补发 hello，默认 30000 */
    /** 中继口令，随首帧 hello 一起发；NULL 或空串表示不校验（局域网老部署）。
     *  中继一旦放在公网上就必须填——8780 是裸 TCP，没有口令等于谁都能蹭着
     *  烧你的识别和翻译额度。同样指向调用方持有的常量字符串。 */
    const char *token;
    /** 上行是否用 Opus 编码（固件在 app_opus_init 成功后置位）。
     *  只影响 hello 里 caps.opus 的取值：中继据此知道该用哪种解码，但
     *  实际以帧类型为准（0x01=裸 PCM，0x04=Opus），所以协商只是提示。 */
    bool opus_up;
} app_transport_config_t;

/** 下行 PCM 回调；在传输任务里执行，实现方必须快速返回（投队列，不做 IO）。 */
typedef void (*app_transport_audio_fn)(void *ctx, const uint8_t *pcm, uint32_t bytes, uint16_t seq);
/** 下行事件回调；json 以 NUL 结尾，bytes 不含结尾。 */
typedef void (*app_transport_event_fn)(void *ctx, const char *json, uint32_t bytes);

/** 运行统计快照（值拷贝）。 */
typedef struct {
    bool     connected;    /**< socket 已连上 */
    uint8_t  link;         /**< app_transport_link_t */
    uint32_t tx_frames;    /**< 已发出的帧数（含事件） */
    uint32_t rx_frames;    /**< 已收到的帧数 */
    uint32_t tx_bytes;     /**< 已发出字节（含帧头） */
    uint32_t rx_bytes;     /**< 已收到字节（含帧头） */
    uint32_t tx_dropped;   /**< 发送队列满而丢弃的帧数 */
    uint32_t tx_stalls;    /**< 发送超时（链路在堵但没死）的次数；不再重连 */
    uint32_t bad_frames;   /**< 帧头非法/长度越界次数 */
    uint32_t reconnects;   /**< 重连次数 */
    uint32_t rtt_us;       /**< 最近一次往返时延（按 seq 匹配，仅回环形态有效） */
} app_transport_stats_t;

/** 不透明句柄；线程与生命周期契约见 ../README.md。 */
typedef struct app_transport *app_transport_handle_t;

/** 填默认参数：host=NULL 由调用方补，其余给保守值。 */
void app_transport_config_default(app_transport_config_t *out);

/** 创建句柄，不建立连接；host 必须非 NULL 且寿命长于句柄。 */
esp_err_t app_transport_create(const app_transport_config_t *cfg, app_transport_handle_t *out);

/** 注册下行回调；必须在 start() 之前调用，之后只读。 */
esp_err_t app_transport_set_downlink(app_transport_handle_t h, app_transport_audio_fn audio,
                                    app_transport_event_fn event, void *ctx);

/** 起传输任务（连接、收发、重连）；重复调用返回 ESP_OK。 */
esp_err_t app_transport_start(app_transport_handle_t h);

/** 排队发送一帧 AUDIO_UP；队列满则丢最旧并累计 tx_dropped，绝不阻塞音频任务。 */
esp_err_t app_transport_send_audio(app_transport_handle_t h, const uint8_t *pcm, uint32_t bytes);

/** 发送一个上行 Opus 包。语义与 send_audio 相同，只是帧类型换成 0x04、
 *  载荷小得多（约 120 B vs 1280 B）。 */
esp_err_t app_transport_send_audio_opus(app_transport_handle_t h, const uint8_t *pkt, uint32_t bytes);

/** 排队发送一帧 EVENT（JSON）；同样不阻塞。 */
esp_err_t app_transport_send_event(app_transport_handle_t h, const char *json);

/** 读统计快照，可从任意任务调用。 */
esp_err_t app_transport_read_stats(app_transport_handle_t h, app_transport_stats_t *out);

/** 停任务、关 socket、释放句柄；可重复调用。 */
esp_err_t app_transport_destroy(app_transport_handle_t *h);
