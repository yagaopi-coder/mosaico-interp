// SPDX-License-Identifier: Apache-2.0
#pragma once

#include <stdbool.h>
#include <stdint.h>

#include "esp_err.h"

#ifdef __cplusplus
extern "C" {
#endif

/** 一行原文的 UTF-8 上限：屏上只放得下一行（约 21 个汉字）。 */
#define APP_SESSION_SRC_MAX 96
/** 译文上限：两行西文，按 384 px 宽 18 px 字号算约 84 字符。 */
#define APP_SESSION_DST_MAX 160

/** 最近一句字幕快照。空串表示这一句还没到，调用方按「无字幕」处理。 */
typedef struct {
    char     src[APP_SESSION_SRC_MAX]; /**< 原文（中文），UTF-8 */
    char     dst[APP_SESSION_DST_MAX]; /**< 译文（英文），UTF-8 */
    uint32_t age_ms;                   /**< 距到达的毫秒数，用于超时清屏 */
    uint32_t segments;                 /**< 累计收到多少句，0 表示还没开口 */
    bool     valid;                    /**< src/dst 是否有内容 */
    /** 中继已经收下这一段、还在识别翻译（收到 status 事件、没收到 mt）。
     *  屏上据此显示"正在翻译，请稍候"，否则用户在这 2~3 s 里会以为没在听。 */
    bool     thinking;
} app_session_subtitle_t;

/** 最多认几个语言对。中继现在下发 8 个（中英/中日/普转粤/粤转普/中法/中西/中波/中韩），
 *  这里必须 ≥8，否则超出部分被静默丢弃——屏幕上永远切不到后四个，
 *  而且没有任何报错，最难查。加语言时两边一起改。 */
#define APP_SESSION_PAIRS_MAX 10
/** 语言对 id 的长度上限："zh:yue" 6 字符 + NUL。 */
#define APP_SESSION_PAIR_ID_MAX 8
/** 屏显标签上限："中/英" 的 UTF-8 是 7 字节 + NUL。 */
#define APP_SESSION_PAIR_LABEL_MAX 16

/** 不透明句柄；线程与生命周期契约见 ../README.md。 */
typedef struct app_session *app_session_handle_t;

/** 建立会话实例。*out 失败时置 NULL。 */
esp_err_t app_session_create(app_session_handle_t *out_handle);

/** 中继事件入口：签名与 app_transport_event_fn 一致，可直接注册到链路。
 * 只认 `{"t":"mt",...}`，其余事件忽略；在链路任务里被调用，不阻塞、不分配。 */
void app_session_on_event(void *ctx, const char *json, uint32_t bytes);

/** 取最近一句字幕；没有则 valid=false 且字符串为空。可在任意任务调用。 */
esp_err_t app_session_read_subtitle(app_session_handle_t handle, app_session_subtitle_t *out);

/** 当前语言对的屏显标签（"中/英"）。没有则给空串。任意任务可调用。 */
esp_err_t app_session_pair_label(app_session_handle_t handle, char *out, size_t cap);

/** 当前语言对的 id（"zh:fr"），给屏上方向条翻成两个语言全称用。
 * 没有语言对时给空串并返回 ESP_ERR_INVALID_STATE。任意任务可调用。 */
esp_err_t app_session_pair_id(app_session_handle_t handle, char *out, size_t cap);

/** 按 id（"zh:fr"）直接选中某个语言对，本地立即生效、不等中继 ack。
 * 表里没有这个 id 时返回 ESP_ERR_NOT_FOUND，不动当前选择。任意任务可调用。 */
esp_err_t app_session_select_pair(app_session_handle_t handle, const char *id);

/** 切到下一个语言对，把要发给中继的 id（"zh:ja"）写进 out 并返回 ESP_OK。
 * 只做乐观切换：真正的确认走 pair_ack，收到后以中继为准。
 * 中继没下发过 pairs 时返回 ESP_ERR_INVALID_STATE。 */
esp_err_t app_session_cycle_pair(app_session_handle_t handle, char *out, size_t cap);

/** 释放实例并把 *handle 置 NULL；可重复调用。调用前须先摘掉链路回调。 */
esp_err_t app_session_destroy(app_session_handle_t *handle);

#ifdef __cplusplus
}
#endif
