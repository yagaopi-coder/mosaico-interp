// SPDX-License-Identifier: Apache-2.0

#include "app_session.h"

#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "esp_timer.h"
#include "freertos/FreeRTOS.h"

/* 生产者是链路任务（net_task），消费者是 UI 渲染任务；两边只交换这 256 字节，
 * 用自旋锁把拷贝做成临界区，比"双缓冲 + 序号"省事且不会有撕裂。 */
struct app_session {
    portMUX_TYPE            mux;
    app_session_subtitle_t  sub;
    int64_t                 stamp_us;
    uint32_t                segments;
    /* 中继收下这一段、还在识别翻译：收 status 置位，收 mt/empty/error 清位。
     * 超时由读取侧兜底，这里只存"什么时候置的"。 */
    bool                    thinking;
    int64_t                 think_us;
    /* ---- 语言对：中继在 hello_ack 里下发一张可选表，设备按它做菜单 ---- */
    char                    pairs[APP_SESSION_PAIRS_MAX][APP_SESSION_PAIR_ID_MAX];
    uint8_t                 pair_count;
    uint8_t                 pair_idx;
};

/* 在一层扁平 JSON 里找 "key" 后面的值起点。
 * 只按字面找，不跳过字符串内容——本工程的事件由中继生成，键名不会出现在值里。 */
static const char *find_value(const char *json, const char *key)
{
    const size_t klen = strlen(key);
    const char *p = json;
    while ((p = strchr(p, '"')) != NULL) {
        p += 1;
        if (strncmp(p, key, klen) == 0 && p[klen] == '"') {
            const char *q = p + klen + 1;
            while (*q == ' ' || *q == '\t' || *q == '\r' || *q == '\n') {
                q++;
            }
            if (*q != ':') {
                continue; /* 同名但不是这个键（例如值里出现），继续往后找 */
            }
            q++;
            while (*q == ' ' || *q == '\t' || *q == '\r' || *q == '\n') {
                q++;
            }
            return q;
        }
    }
    return NULL;
}

static int hex4(const char *p, uint32_t *out)
{
    uint32_t v = 0;
    for (int i = 0; i < 4; i++) {
        const char c = p[i];
        v <<= 4;
        if (c >= '0' && c <= '9') {
            v |= (uint32_t)(c - '0');
        } else if (c >= 'a' && c <= 'f') {
            v |= (uint32_t)(c - 'a' + 10);
        } else if (c >= 'A' && c <= 'F') {
            v |= (uint32_t)(c - 'A' + 10);
        } else {
            return -1;
        }
    }
    *out = v;
    return 0;
}

/* 写一个码点；返回字节数，0 表示放不下（调用方停手，绝不留半个字符）。 */
static size_t put_utf8(char *out, size_t room, uint32_t cp)
{
    if (cp == 0) {
        return 0;
    }
    if (cp < 0x80) {
        if (room < 2) {
            return 0;
        }
        out[0] = (char)cp;
        return 1;
    }
    if (cp < 0x800) {
        if (room < 3) {
            return 0;
        }
        out[0] = (char)(0xC0 | (cp >> 6));
        out[1] = (char)(0x80 | (cp & 0x3F));
        return 2;
    }
    if (cp < 0x10000) {
        if (room < 4) {
            return 0;
        }
        out[0] = (char)(0xE0 | (cp >> 12));
        out[1] = (char)(0x80 | ((cp >> 6) & 0x3F));
        out[2] = (char)(0x80 | (cp & 0x3F));
        return 3;
    }
    if (room < 5) {
        return 0;
    }
    out[0] = (char)(0xF0 | (cp >> 18));
    out[1] = (char)(0x80 | ((cp >> 12) & 0x3F));
    out[2] = (char)(0x80 | ((cp >> 6) & 0x3F));
    out[3] = (char)(0x80 | (cp & 0x3F));
    return 4;
}

/* 取一个 JSON 字符串值，按 UTF-8 截断（不切半个字），出界即停。 */
static void copy_json_string(const char *p, char *out, size_t cap)
{
    size_t used = 0;
    out[0] = '\0';
    if (!p || *p != '"' || cap < 2) {
        return;
    }
    p += 1;
    while (*p != '\0' && *p != '"') {
        if (*p != '\\') {
            const uint8_t b = (uint8_t)*p;
            if (b < 0x20) { /* 裸控制字符：不该出现，直接丢 */
                p++;
                continue;
            }
            size_t n = 1;
            if ((b >> 5) == 0x6) {
                n = 2;
            } else if ((b >> 4) == 0xE) {
                n = 3;
            } else if ((b >> 3) == 0x1E) {
                n = 4;
            }
            if (used + n + 1 > cap) {
                break;
            }
            memcpy(out + used, p, n);
            used += n;
            p += n;
            continue;
        }

        p++;
        uint32_t cp;
        switch (*p) {
        case 'n': cp = '\n'; p++; break;
        case 't': cp = '\t'; p++; break;
        case 'r': cp = '\r'; p++; break;
        case 'b': cp = '\b'; p++; break;
        case 'f': cp = '\f'; p++; break;
        case 'u':
            if (hex4(p + 1, &cp) != 0) {
                p++;
                continue;
            }
            p += 5;
            /* 代理对合成一个码点，否则中文扩展区会是两个方块 */
            if (cp >= 0xD800 && cp <= 0xDBFF && p[0] == '\\' && p[1] == 'u') {
                uint32_t low;
                if (hex4(p + 2, &low) == 0 && low >= 0xDC00 && low <= 0xDFFF) {
                    cp = 0x10000 + ((cp - 0xD800) << 10) + (low - 0xDC00);
                    p += 6;
                }
            }
            break;
        case '\0':
            goto done;
        default: /* \" \\ \/ 等：字符本身就是结果 */
            cp = (uint8_t)*p;
            p++;
            break;
        }

        const size_t n = put_utf8(out + used, cap - used, cp);
        if (n == 0) {
            break;
        }
        used += n;
    }
done:
    out[used] = '\0';
}

esp_err_t app_session_create(app_session_handle_t *out_handle)
{
    if (!out_handle) {
        return ESP_ERR_INVALID_ARG;
    }
    *out_handle = NULL;

    struct app_session *s = calloc(1, sizeof(*s));
    if (!s) {
        return ESP_ERR_NO_MEM;
    }
    s->mux = (portMUX_TYPE)portMUX_INITIALIZER_UNLOCKED;
    /* 🔴 内置默认语言对表：别等中继下发。
     * 2026-12-02 实机踩到——设备没连上中继时 pair_count=0，UI 拿到的 pair_id 是空串，
     * 两个方向胶囊被写成空白，用户看到的是"没有语言显示"而且找不到地方点。
     * 设备本来就知道自己支持哪几门语言，默认表放这里，中继的 hello_ack 到了再覆盖。 */
    static const char *const k_builtin_pairs[] = {
        "zh:en", "zh:ja", "zh:ko", "zh:fr", "zh:es", "zh:pl", "zh:yue", "yue:zh",
    };
    const size_t builtin_n = sizeof(k_builtin_pairs) / sizeof(k_builtin_pairs[0]);
    for (size_t i = 0; i < builtin_n && i < APP_SESSION_PAIRS_MAX; i++) {
        snprintf(s->pairs[i], APP_SESSION_PAIR_ID_MAX, "%s", k_builtin_pairs[i]);
    }
    s->pair_count = (uint8_t)(builtin_n < APP_SESSION_PAIRS_MAX ? builtin_n
                                                              : APP_SESSION_PAIRS_MAX);
    s->pair_idx = 0;
    *out_handle = s;
    return ESP_OK;
}

/* ---- 语言对 -------------------------------------------------------- */

/* id 到屏显标签的映射。为什么在设备侧翻译而不是让中继发标签：
 * 一个 id（"zh:ja"）只有 5 字节，发标签要多一倍流量，而且中继那边哪天改文案，
 * 设备就得跟着改字库。表里没有的 id 就原样显示，最多难看，不会空白。 */
static const char *pair_display(const char *id)
{
    if (strcmp(id, "zh:en") == 0) {
        return "中/英";
    }
    if (strcmp(id, "zh:ja") == 0) {
        return "中/日";
    }
    /* 用「转」而不是箭头 →：箭头 U+2192 不在字库的汉字区里，gspc 烘字形时
     * 不带它，屏上就是空框（而且 bundle 大小一个字节都不变，很难察觉）。
     * 三个汉字都在字库里，一眼看得懂方向。 */
    if (strcmp(id, "zh:yue") == 0) {
        return "普转粤";
    }
    if (strcmp(id, "yue:zh") == 0) {
        return "粤转普";
    }
    /* 双向对用「/」，单向对用「转」——沿用中/英、中/日 与 普转粤 的既有写法，
     * 用户一眼能分出「点一下会反过来」和「只能一个方向」。
     * 法/西/波/韩 四个字都在 zh_charset.txt 里，已随 ui_apps.bin 烘进屏上字库，
     * 不需要重烘字库（重烘才会动 9 MB 的 ui_apps 分区）。 */
    if (strcmp(id, "zh:fr") == 0) {
        return "中/法";
    }
    if (strcmp(id, "zh:es") == 0) {
        return "中/西";
    }
    if (strcmp(id, "zh:pl") == 0) {
        return "中/波";
    }
    if (strcmp(id, "zh:ko") == 0) {
        return "中/韩";
    }
    return id;
}

/* 在 pairs 数组里找 id 的下标；找不到返回 -1。 */
static int pair_index(const struct app_session *s, const char *id)
{
    for (uint8_t i = 0; i < s->pair_count; i++) {
        if (strcmp(s->pairs[i], id) == 0) {
            return (int)i;
        }
    }
    return -1;
}

/* hello_ack 里解析 "pairs":["zh:en","zh:ja"] 与 "pair":"zh:en"。 */
static void parse_hello(struct app_session *s, const char *json)
{
    char ids[APP_SESSION_PAIRS_MAX][APP_SESSION_PAIR_ID_MAX];
    uint8_t n = 0;

    const char *p = find_value(json, "pairs");
    if (p && *p == '[') {
        p++;
        while (*p != '\0' && n < APP_SESSION_PAIRS_MAX) {
            while (*p == ' ' || *p == ',' || *p == '\t' || *p == '\n') {
                p++;
            }
            if (*p != '"') {
                break;
            }
            copy_json_string(p, ids[n], sizeof(ids[n]));
            const char *close = strchr(p + 1, '"'); /* id 是纯 ASCII，没有转义 */
            if (!close) {
                break;
            }
            if (ids[n][0] != '\0') {
                n++;
            }
            p = close + 1;
        }
    }

    char cur[APP_SESSION_PAIR_ID_MAX];
    copy_json_string(find_value(json, "pair"), cur, sizeof(cur));

    int idx = 0;
    if (cur[0] != '\0') {
        for (uint8_t i = 0; i < n; i++) {
            if (strcmp(ids[i], cur) == 0) {
                idx = (int)i;
                break;
            }
        }
    }

    taskENTER_CRITICAL(&s->mux);
    if (n > 0) {
        memcpy(s->pairs, ids, sizeof(s->pairs));
        s->pair_count = n;
    }
    s->pair_idx = (uint8_t)idx;
    taskEXIT_CRITICAL(&s->mux);
}

/* pair_ack 里解析 "pair":"zh:ja"：设备是乐观切换，这里把下标纠正到中继实际生效的那个。 */
static void apply_pair_ack(struct app_session *s, const char *json)
{
    char cur[APP_SESSION_PAIR_ID_MAX];
    copy_json_string(find_value(json, "pair"), cur, sizeof(cur));
    if (cur[0] == '\0') {
        return;
    }
    taskENTER_CRITICAL(&s->mux);
    const int idx = pair_index(s, cur);
    if (idx >= 0) {
        s->pair_idx = (uint8_t)idx;
    }
    taskEXIT_CRITICAL(&s->mux);
}

void app_session_on_event(void *ctx, const char *json, uint32_t bytes)
{
    (void)bytes; /* 事件已由链路层补 NUL，按 C 字符串处理 */
    struct app_session *s = ctx;
    if (!s || !json) {
        return;
    }
    const char *kind = find_value(json, "t");
    if (!kind) {
        return;
    }
    if (strncmp(kind, "\"hello_ack\"", 11) == 0) {
        parse_hello(s, json);
        return;
    }
    if (strncmp(kind, "\"pair_ack\"", 10) == 0) {
        apply_pair_ack(s, json);
        return;
    }
    if (strncmp(kind, "\"status\"", 8) == 0) {
        /* 中继收下了这一段，正在跑 ASR/MT/TTS。这时候麦克风还开着，但用户
         * 完全看不到任何反馈，会以为没在听——把它标出来，屏幕上显示"翻译中"。 */
        taskENTER_CRITICAL(&s->mux);
        s->thinking = true;
        s->think_us = esp_timer_get_time();
        taskEXIT_CRITICAL(&s->mux);
        return;
    }
    if (strncmp(kind, "\"empty\"", 7) == 0 || strncmp(kind, "\"error\"", 7) == 0) {
        /* 这一段没结果（没听清 / 被护栏挡了 / 流水线出错）：赶紧把"翻译中"
         * 熄掉，否则屏上会一直挂着等待提示。 */
        taskENTER_CRITICAL(&s->mux);
        s->thinking = false;
        taskEXIT_CRITICAL(&s->mux);
        return;
    }
    if (strncmp(kind, "\"mt\"", 4) != 0) {
        return;
    }

    char src[APP_SESSION_SRC_MAX];
    char dst[APP_SESSION_DST_MAX];
    copy_json_string(find_value(json, "src"), src, sizeof(src));
    copy_json_string(find_value(json, "dst"), dst, sizeof(dst));
    if (src[0] == '\0' && dst[0] == '\0') {
        return;
    }

    taskENTER_CRITICAL(&s->mux);
    memcpy(s->sub.src, src, sizeof(src));
    memcpy(s->sub.dst, dst, sizeof(dst));
    s->segments += 1;
    s->sub.segments = s->segments;
    s->sub.valid = true;
    s->thinking = false;
    s->stamp_us = esp_timer_get_time();
    taskEXIT_CRITICAL(&s->mux);
}

esp_err_t app_session_read_subtitle(app_session_handle_t handle, app_session_subtitle_t *out)
{
    if (!handle || !out) {
        return ESP_ERR_INVALID_ARG;
    }
    int64_t stamp;
    int64_t think_us;
    bool thinking;
    taskENTER_CRITICAL(&handle->mux);
    *out = handle->sub;
    stamp = handle->stamp_us;
    thinking = handle->thinking;
    think_us = handle->think_us;
    taskEXIT_CRITICAL(&handle->mux);

    /* 中继那边一句最多 7 s，加上排队和一次重试，8 s 还没结果就当它没结果。
     * 没有这道超时，中继某次异常会把"翻译中"永久挂在屏上。 */
    if (thinking) {
        const int64_t held_ms = (esp_timer_get_time() - think_us) / 1000;
        out->thinking = held_ms >= 0 && held_ms < 8000;
    } else {
        out->thinking = false;
    }

    if (out->valid) {
        const int64_t age_ms = (esp_timer_get_time() - stamp) / 1000;
        out->age_ms = age_ms > 0 ? (uint32_t)age_ms : 0;
    } else {
        out->age_ms = 0;
    }
    return ESP_OK;
}

esp_err_t app_session_pair_label(app_session_handle_t handle, char *out, size_t cap)
{
    if (!handle || !out || cap < 2) {
        return ESP_ERR_INVALID_ARG;
    }
    out[0] = '\0';
    char id[APP_SESSION_PAIR_ID_MAX];
    taskENTER_CRITICAL(&handle->mux);
    const bool have = handle->pair_count > 0;
    if (have) {
        memcpy(id, handle->pairs[handle->pair_idx], sizeof(id));
    }
    taskEXIT_CRITICAL(&handle->mux);
    if (!have) {
        return ESP_OK;
    }
    const char *label = pair_display(id);
    size_t i = 0;
    while (label[i] != '\0' && i + 1 < cap) { /* 标签都是短 ASCII/CJK，按字节拷 */
        out[i] = label[i];
        i++;
    }
    out[i] = '\0';
    return ESP_OK;
}

esp_err_t app_session_pair_id(app_session_handle_t handle, char *out, size_t cap)
{
    if (!handle || !out || cap < APP_SESSION_PAIR_ID_MAX) {
        return ESP_ERR_INVALID_ARG;
    }
    out[0] = '\0';
    taskENTER_CRITICAL(&handle->mux);
    const bool have = handle->pair_count > 0;
    if (have) {
        memcpy(out, handle->pairs[handle->pair_idx], APP_SESSION_PAIR_ID_MAX);
    }
    taskEXIT_CRITICAL(&handle->mux);
    /* 没有语言对时给空串而不是报错：屏上方向条留空比显示一个假语言好。 */
    return have ? ESP_OK : ESP_ERR_INVALID_STATE;
}

/** 按 id 直接选中某个语言对。
 * UI 的抽屉是"点哪个就是哪个"，不是"切下一个"——必须能跳着选。
 * 本地先生效，不等中继 ack：中继没连上时用户至少能看到方向变了。 */
esp_err_t app_session_select_pair(app_session_handle_t handle, const char *id)
{
    if (!handle || !id || id[0] == '\0') {
        return ESP_ERR_INVALID_ARG;
    }
    esp_err_t err = ESP_ERR_NOT_FOUND;
    taskENTER_CRITICAL(&handle->mux);
    for (uint8_t i = 0; i < handle->pair_count; i++) {
        if (strcmp(handle->pairs[i], id) == 0) {
            handle->pair_idx = i;
            err = ESP_OK;
            break;
        }
    }
    taskEXIT_CRITICAL(&handle->mux);
    return err;
}

esp_err_t app_session_cycle_pair(app_session_handle_t handle, char *out, size_t cap)
{
    if (!handle || !out || cap < APP_SESSION_PAIR_ID_MAX) {
        return ESP_ERR_INVALID_ARG;
    }
    out[0] = '\0';
    taskENTER_CRITICAL(&handle->mux);
    if (handle->pair_count < 2) {
        /* 只有一个（或没有）语言对：没什么可切的，别假装切成功 */
        taskEXIT_CRITICAL(&handle->mux);
        return ESP_ERR_INVALID_STATE;
    }
    handle->pair_idx = (uint8_t)((handle->pair_idx + 1) % handle->pair_count);
    memcpy(out, handle->pairs[handle->pair_idx], APP_SESSION_PAIR_ID_MAX);
    taskEXIT_CRITICAL(&handle->mux);
    return ESP_OK;
}

esp_err_t app_session_destroy(app_session_handle_t *handle)
{
    if (!handle) {
        return ESP_ERR_INVALID_ARG;
    }
    struct app_session *s = *handle;
    if (!s) {
        return ESP_OK;
    }
    free(s);
    *handle = NULL;
    return ESP_OK;
}
