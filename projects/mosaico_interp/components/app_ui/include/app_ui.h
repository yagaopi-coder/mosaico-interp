// SPDX-License-Identifier: Apache-2.0
#pragma once

#include <stdbool.h>
#include <stdint.h>

#include "esp_gsp.h"

#ifdef __cplusplus
extern "C" {
#endif

/** 字幕缓冲上限（字节，UTF-8）：与屏上一行/两行的容量对齐，不是字符数。 */
#define APP_UI_SUB_SRC_MAX 96
#define APP_UI_SUB_DST_MAX 160
/** 译文行数。两行只有 84 列，一句话译出来常有 120 字符以上，会被切在半句上；
 *  三行 42 列装得下 126 列，正好覆盖中继侧 120 字符的上限。 */
#define APP_UI_SUB_LINES 3

/** 遥测值快照：只含数值，格式化字符串由 UI 组件自己负责。 */
typedef struct {
    bool     audio_ok;        /**< 音频链路在跑且无初始化错误 */
    uint32_t sample_rate_hz;  /**< 实际采样率，0 表示未初始化 */
    uint32_t block_bytes;     /**< 每块字节数（一帧 PCM 载荷） */
    uint32_t frames;          /**< 累计帧数 */
    uint32_t errors;          /**< 累计读错次数 */
    uint32_t dropouts;        /**< 累计丢段次数（DMA 溢出） */
    uint32_t tx_frames;       /**< 上行已发帧数 */
    uint32_t rtt_ms;          /**< 最近一次往返时延（毫秒） */
    uint32_t drops;           /**< 丢帧合计（上行队列 + 下行播放） */
    uint16_t peak;            /**< 最近峰值 0..32767 */
    uint8_t  level_pct;       /**< 峰值折算电平 0..100 */
    uint8_t  mode;            /**< 1 = 正在采集，2 = 正在回放，0 = 空闲 */
    /** 中继已收下这一段、还在识别翻译。屏上要显示"翻译中"，否则这 2~3 s
     *  既没字幕也没声音，用户以为系统没在听。 */
    bool     thinking;
    uint8_t  link;            /**< 0=断 1=连接中 2=通 3=故障 */
    int      error_code;      /**< 初始化错误码，0 正常 */

    /* 当前语言对的屏显标签（"中/英"）。空串表示中继还没下发语言对表。 */
    char     pair_text[20];

    /* 字幕：原文一行 + 译文两行。字符串为空表示这一句还没有/已超时。 */
    char     sub_src[APP_UI_SUB_SRC_MAX]; /**< 原文（中文），UTF-8 */
    char     sub_dst[APP_UI_SUB_DST_MAX]; /**< 译文（英文），UTF-8 */
    uint32_t sub_age_ms;      /**< 距这一句到达的毫秒数，用于超时清屏 */
    uint32_t sub_segments;    /**< 累计句数；变化即代表新的一句 */
} app_ui_telemetry_t;

/** 拉取遥测；在 UI 定时器回调里被调用，ctx 由调用方提供。 */
typedef void (*app_ui_telemetry_fn)(void *ctx, app_ui_telemetry_t *out);

/** 不透明句柄；线程与生命周期契约见 ../README.md。 */
typedef struct app_ui *app_ui_handle_t;

/** 建立界面绑定并启动 100 ms 刷新定时器；src 可为 NULL（此时只显示占位）。
 * ui 必须非 NULL 且寿命长于句柄；*out_handle 失败时置 NULL。 */
esp_gsp_err_t app_ui_create(esp_gsp_handle_t ui, app_ui_telemetry_fn src, void *ctx,
                            app_ui_handle_t *out_handle);

/** 取最近一次渲染的遥测副本；handle/out_snapshot 均须非 NULL。
 * 只能在 UI 循环或派发停止后调用，不是跨线程读。 */
esp_gsp_err_t app_ui_read(app_ui_handle_t handle, app_ui_telemetry_t *out_snapshot);

/** 停定时器、释放实例并把 *handle 置 NULL；可重复调用。
 * 调用前须先停止 UI 派发，且保持 ui 仍存活。 */
esp_gsp_err_t app_ui_destroy(app_ui_handle_t *handle);

#ifdef __cplusplus
}
#endif
