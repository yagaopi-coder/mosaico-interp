// SPDX-License-Identifier: Apache-2.0

#include "app_session.h"

#include <stddef.h>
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
    *out_handle = s;
    return ESP_OK;
}

void app_session_on_event(void *ctx, const char *json, uint32_t bytes)
{
    (void)bytes; /* 事件已由链路层补 NUL，按 C 字符串处理 */
    struct app_session *s = ctx;
    if (!s || !json) {
        return;
    }
    const char *kind = find_value(json, "t");
    if (!kind || strncmp(kind, "\"mt\"", 4) != 0) {
        return; /* hello_ack / status / error 都不影响字幕 */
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
    s->stamp_us = esp_timer_get_time();
    taskEXIT_CRITICAL(&s->mux);
}

esp_err_t app_session_read_subtitle(app_session_handle_t handle, app_session_subtitle_t *out)
{
    if (!handle || !out) {
        return ESP_ERR_INVALID_ARG;
    }
    int64_t stamp;
    taskENTER_CRITICAL(&handle->mux);
    *out = handle->sub;
    stamp = handle->stamp_us;
    taskEXIT_CRITICAL(&handle->mux);

    if (out->valid) {
        const int64_t age_ms = (esp_timer_get_time() - stamp) / 1000;
        out->age_ms = age_ms > 0 ? (uint32_t)age_ms : 0;
    } else {
        out->age_ms = 0;
    }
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
