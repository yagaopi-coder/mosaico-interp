// SPDX-License-Identifier: Apache-2.0

#include "app_ui.h"

#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "bundle_gsp.h"

/** 100 ms tick keeps the meter lively without flooding the render queue. */
#define APP_UI_REFRESH_MS 100
/** Level bar falls back by this divisor per tick; rises instantly. */
#define APP_UI_DECAY_DIV 4
/** 32767 的满量程峰值，用于折算 dBFS。 */
#define APP_UI_PEAK_FULL 32768.0f
/** 播报状态闪烁的节拍：4 个 tick（400 ms）亮、4 个灭。
 *  半双工设备最容易被误解成"没在听"，静态灰字压不住，必须让它闪。 */
#define APP_UI_BLINK_TICKS 4
/** 字幕停留上限：超过就清屏，免得把上一句当成这一句。 */
#define APP_UI_SUB_HOLD_MS 8000
/** 每行可容纳的显示宽度（列）：384 px 宽 / 18 px 字号，汉字算两列。 */
#define APP_UI_SUB_COLUMNS 42

/* Only this implementation observes or mutates the rendered state. */
struct app_ui {
    esp_gsp_handle_t ui;
    app_ui_telemetry_fn source;
    void *source_ctx;
    void *timer;
    app_ui_telemetry_t latest;   /* last pulled values, for app_ui_read */
    uint8_t bar_pct;             /* decayed level actually on screen */
    uint16_t tick;               /* 刷新计数，用来做播报时的闪烁 */
    uint32_t shown_frames;
    uint32_t shown_rtt;
    char status[32];
    char pair[20];                  /* 屏上的语言对标签，避免重复入队重绘 */
    char zh[APP_UI_SUB_SRC_MAX];    /* 屏上现有字幕，避免重复入队重绘 */
    char en[APP_UI_SUB_LINES][APP_UI_SUB_DST_MAX];
    esp_gsp_err_t last_error;
};

static void remember_error(struct app_ui *state, esp_gsp_err_t err)
{
    if (err != ESP_GSP_OK) {
        state->last_error = err;
    }
}

/* Charset of peak_val covers digits, sign, dot and "PEAK dB" letters only. */
static void format_peak(char *buf, size_t len, uint16_t peak)
{
    if (peak == 0) {
        snprintf(buf, len, "PEAK  --- dB");
        return;
    }
    const float dbfs = 20.0f * log10f((float)peak / APP_UI_PEAK_FULL);
    snprintf(buf, len, "PEAK %.1f dB", (double)dbfs);
}

/* Status strings stay inside the label charset: A-Z, 0-9, space, '-', '.', ':'. */
static void format_status(char *buf, size_t len, const app_ui_telemetry_t *t)
{
    if (t->error_code != 0) {
        snprintf(buf, len, "AUDIO ERR 0x%X", (unsigned)t->error_code);
        return;
    }
    if (!t->audio_ok) {
        snprintf(buf, len, "AUDIO IDLE");
        return;
    }
    /* 先报链路，再报音频相位：断链时电平条静止跟麦克风没关系。 */
    switch (t->link) {
    case 0:
        snprintf(buf, len, "RELAY DOWN");
        return;
    case 1:
        snprintf(buf, len, "CONNECTING");
        return;
    case 3:
        snprintf(buf, len, "RELAY FAULT");
        return;
    default:
        break;
    }
    /* 半双工三态。这是用户唯一能判断"现在轮到谁说话"的地方，必须直白：
     *   · 采集：可以说话
     *   · 翻译中：中继已经收下这一段，正在跑识别和翻译（麦克风其实还开着，
     *     但用户在这 2~3 s 里看不到任何反馈，不说清楚就会以为系统没在听）
     *   · 播报：喇叭在响，这时说话会被闸门丢掉，必须停
     * 播报这一条还要闪（见 paint），静态文字在车间光线下看不住。 */
    if (t->mode == 2) {
        snprintf(buf, len, "正在播报，请稍候");
    } else if (t->thinking) {
        snprintf(buf, len, "正在翻译，请稍候");
    } else if (t->mode == 1) {
        snprintf(buf, len, "正在采集，请说话");
    } else {
        snprintf(buf, len, "准备中");
    }
}

/* ---- 字幕 ---------------------------------------------------------- */

/** 一个 UTF-8 序列的字节数（非法首字节按 1 处理，宁可显示怪字符也不死循环）。 */
static size_t utf8_seq(const char *s, size_t i)
{
    const uint8_t b = (uint8_t)s[i];
    if (b < 0x80) {
        return 1;
    }
    if ((b >> 5) == 0x6) {
        return 2;
    }
    if ((b >> 4) == 0xE) {
        return 3;
    }
    if ((b >> 3) == 0x1E) {
        return 4;
    }
    return 1;
}

/** 码点显示宽度：CJK 与全角标点占两列，其余一列。够用即可，不求 wcwidth 完整。 */
static int cp_columns(const char *s, size_t i)
{
    const uint8_t b = (uint8_t)s[i];
    uint32_t cp = b;
    const size_t n = utf8_seq(s, i);
    if (n == 2) {
        cp = ((uint32_t)(b & 0x1F) << 6) | ((uint32_t)s[i + 1] & 0x3F);
    } else if (n == 3) {
        cp = ((uint32_t)(b & 0x0F) << 12) | (((uint32_t)s[i + 1] & 0x3F) << 6) |
             ((uint32_t)s[i + 2] & 0x3F);
    } else if (n == 4) {
        cp = ((uint32_t)(b & 0x07) << 18) | (((uint32_t)s[i + 1] & 0x3F) << 12) |
             (((uint32_t)s[i + 2] & 0x3F) << 6) | ((uint32_t)s[i + 3] & 0x3F);
    }
    return cp >= 0x2E80 ? 2 : 1;
}

/** 拷 len 字节到 dst；不足就少拷一个完整字符，绝不留半个汉字。 */
static void copy_utf8(char *dst, size_t cap, const char *src, size_t len)
{
    size_t i = 0;
    while (i < len) {
        const size_t n = utf8_seq(src, i);
        if (i + n > len || i + n + 1 > cap) {
            break;
        }
        memcpy(dst + i, src + i, n);
        i += n;
    }
    dst[i] = '\0';
}

/** 把一段译文折成 APP_UI_SUB_LINES 行：优先在空格处断，中文没有空格就按列硬断。
 * 三行 42 列约装 126 列，覆盖中继侧 120 字符的上限；真超长就交给 label 的
 * overflow=ellipsis 收尾，不再做第四次折行。 */
static void split_lines(const char *src, char lines[APP_UI_SUB_LINES][APP_UI_SUB_DST_MAX])
{
    for (int i = 0; i < APP_UI_SUB_LINES; i++) {
        lines[i][0] = '\0';
    }
    if (!src || src[0] == '\0') {
        return;
    }

    const char *p = src;
    for (int ln = 0; ln < APP_UI_SUB_LINES; ln++) {
        size_t i = 0;
        int cols = 0;
        while (p[i] != '\0') {
            const int w = cp_columns(p, i);
            if (cols + w > APP_UI_SUB_COLUMNS) {
                break;
            }
            cols += w;
            i += utf8_seq(p, i);
        }

        size_t brk = i;
        if (p[i] != '\0') {
            /* 往回找词边界：只认空格，且不能退得太狠（退过半个行宽就白瞎一行）。 */
            for (size_t k = i; k > 0; k--) {
                if (p[k - 1] == ' ') {
                    if (k - 1 > i / 2) {
                        brk = k - 1;
                    }
                    break;
                }
            }
        }
        while (brk > 0 && p[brk - 1] == ' ') {
            brk--;
        }
        copy_utf8(lines[ln], APP_UI_SUB_DST_MAX, p, brk);

        p += brk;
        while (*p == ' ') {
            p++;
        }
        if (*p == '\0') {
            return;
        }
    }
}

/* 字幕四行：源文一行（暗），译文三行（亮）。超时或无内容就清空。 */
static void paint_subtitle(struct app_ui *state, const app_ui_telemetry_t *t)
{
    char zh[APP_UI_SUB_SRC_MAX] = "";
    char en[APP_UI_SUB_LINES][APP_UI_SUB_DST_MAX];
    for (int i = 0; i < APP_UI_SUB_LINES; i++) {
        en[i][0] = '\0';
    }

    if (t->sub_segments > 0 && t->sub_age_ms <= APP_UI_SUB_HOLD_MS) {
        copy_utf8(zh, sizeof(zh), t->sub_src, strlen(t->sub_src));
        split_lines(t->sub_dst, en);
    }

    if (strcmp(state->zh, zh) != 0) {
        if (gsp_interp_sub_zh_set_text(state->ui, zh) == ESP_GSP_OK) {
            snprintf(state->zh, sizeof(state->zh), "%s", zh);
        }
    }
    for (int i = 0; i < APP_UI_SUB_LINES; i++) {
        if (strcmp(state->en[i], en[i]) == 0) {
            continue;
        }
        esp_gsp_err_t rc;
        switch (i) {
        case 0:
            rc = gsp_interp_sub_en1_set_text(state->ui, en[i]);
            break;
        case 1:
            rc = gsp_interp_sub_en2_set_text(state->ui, en[i]);
            break;
        default:
            rc = gsp_interp_sub_en3_set_text(state->ui, en[i]);
            break;
        }
        if (rc == ESP_GSP_OK) {
            /* 用 copy_utf8 而不是 snprintf：en 是二维数组，en[i] 退化后长度对编译器
             * 不可知，%s 会触发 -Werror=format-truncation（说可能写 479 字节）。 */
            copy_utf8(state->en[i], sizeof(state->en[i]), en[i], strlen(en[i]));
        }
    }
}

static void paint(struct app_ui *state, const app_ui_telemetry_t *t)
{
    char buf[32];

    if (t->level_pct >= state->bar_pct) {
        state->bar_pct = t->level_pct;
    } else {
        state->bar_pct = (uint8_t)(((uint32_t)state->bar_pct *
                                        (APP_UI_DECAY_DIV - 1) +
                                    t->level_pct) /
                                   APP_UI_DECAY_DIV);
    }
    remember_error(state, gsp_interp_level_set_value(state->ui, state->bar_pct));

    format_peak(buf, sizeof(buf), t->peak);
    remember_error(state, gsp_interp_peak_val_set_text(state->ui, buf));

    /* 语言对标签：右上角那个可以点的地方。切成下一个由 main 的触摸任务负责，
     * UI 这里只负责把中继确认过的结果画出来。 */
    if (strcmp(state->pair, t->pair_text) != 0) {
        if (gsp_interp_pair_val_set_text(state->ui, t->pair_text) == ESP_GSP_OK) {
            snprintf(state->pair, sizeof(state->pair), "%s", t->pair_text);
        }
    }

    format_status(buf, sizeof(buf), t);
    state->tick += 1;
    /* 播报时闪：亮 400 ms、灭 400 ms。灭的时候写成空格而不是空串——
     * 空串在 GSP 里是"不更新"，标签会停在上一段文字上。 */
    if (t->mode == 2 && ((state->tick / APP_UI_BLINK_TICKS) & 1u) != 0) {
        snprintf(buf, sizeof(buf), " ");
    }
    if (strcmp(state->status, buf) != 0) {
        if (gsp_interp_state_tip_set_text(state->ui, buf) == ESP_GSP_OK) {
            memcpy(state->status, buf, sizeof(state->status));
            state->status[sizeof(state->status) - 1] = '\0';
        }
    }

    snprintf(buf, sizeof(buf), "%u Hz", (unsigned)t->sample_rate_hz);
    remember_error(state, gsp_interp_rate_val_set_text(state->ui, buf));

    snprintf(buf, sizeof(buf), "%u B", (unsigned)t->block_bytes);
    remember_error(state, gsp_interp_buf_val_set_text(state->ui, buf));

    if (t->tx_frames != state->shown_frames) {
        snprintf(buf, sizeof(buf), "%u", (unsigned)t->tx_frames);
        if (gsp_interp_frames_val_set_text(state->ui, buf) == ESP_GSP_OK) {
            state->shown_frames = t->tx_frames;
        }
    }
    if (t->rtt_ms != state->shown_rtt) {
        snprintf(buf, sizeof(buf), "%u MS", (unsigned)t->rtt_ms);
        if (gsp_interp_errs_val_set_text(state->ui, buf) == ESP_GSP_OK) {
            state->shown_rtt = t->rtt_ms;
        }
    }
    paint_subtitle(state, t);
    state->latest = *t;
}

static void refresh_tick(esp_gsp_handle_t ui, void *ctx)
{
    (void)ui;
    struct app_ui *state = ctx;
    app_ui_telemetry_t t = {0};
    if (state->source) {
        state->source(state->source_ctx, &t);
    }
    paint(state, &t);
}

esp_gsp_err_t app_ui_create(esp_gsp_handle_t ui, app_ui_telemetry_fn src, void *ctx,
                            app_ui_handle_t *out_handle)
{
    if (!out_handle || !ui) {
        if (out_handle) {
            *out_handle = NULL;
        }
        return ESP_GSP_ERR_INVALID_ARG;
    }
    *out_handle = NULL;

    struct app_ui *state = calloc(1, sizeof(*state));
    if (!state) {
        return ESP_GSP_ERR_NO_MEM;
    }
    state->ui = ui;
    state->source = src;
    state->source_ctx = ctx;
    /* 缓存里塞一个不可能出现的值：否则"要显示的也是空串"时 strcmp 相等，
     * 首帧什么都不会写，场景里烤进去的示例文本会一直留在屏上。 */
    state->zh[0] = '\x01';
    state->pair[0] = '\x01';
    for (int i = 0; i < APP_UI_SUB_LINES; i++) {
        state->en[i][0] = '\x01';
    }

    /* Paint one frame before dispatch starts so the panel is never blank. */
    app_ui_telemetry_t initial = {0};
    if (src) {
        src(ctx, &initial);
    }
    paint(state, &initial);

    esp_gsp_err_t err = state->last_error;
    if (err == ESP_GSP_OK) {
        state->timer = esp_gsp_timer_create(ui, APP_UI_REFRESH_MS, refresh_tick, state);
        if (!state->timer) {
            err = ESP_GSP_ERR_NO_MEM;
        }
    }
    if (err != ESP_GSP_OK) {
        free(state);
        return err;
    }
    *out_handle = state;
    return ESP_GSP_OK;
}

esp_gsp_err_t app_ui_read(app_ui_handle_t handle, app_ui_telemetry_t *out_snapshot)
{
    if (!handle || !out_snapshot) {
        return ESP_GSP_ERR_INVALID_ARG;
    }
    *out_snapshot = handle->latest;
    return ESP_GSP_OK;
}

esp_gsp_err_t app_ui_destroy(app_ui_handle_t *handle)
{
    if (!handle) {
        return ESP_GSP_ERR_INVALID_ARG;
    }
    struct app_ui *state = *handle;
    if (!state) {
        return ESP_GSP_OK;
    }
    if (state->timer) {
        const esp_gsp_err_t err = esp_gsp_timer_delete(state->ui, state->timer);
        if (err != ESP_GSP_OK) {
            return err;
        }
        state->timer = NULL;
    }
    free(state);
    *handle = NULL;
    return ESP_GSP_OK;
}
