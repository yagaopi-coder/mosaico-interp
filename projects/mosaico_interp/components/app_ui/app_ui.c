// SPDX-License-Identifier: Apache-2.0

#include "app_ui.h"

#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "esp_log.h"
#include "bundle_gsp.h"

static const char *APP_UI_TAG = "app_ui";

/** 100 ms tick keeps the meter lively without flooding the render queue. */
#define APP_UI_REFRESH_MS 100
/** Level bar falls back by this divisor per tick; rises instantly. */
#define APP_UI_DECAY_DIV 4
/** 32767 的满量程峰值，用于折算 dBFS。 */
#define APP_UI_PEAK_FULL 32768.0f
/** 字幕停留上限。原来 8 s，太短——同传时人一低头再抬头，译文已经清空了，
 *  看起来就像"根本没翻译"（2026-12-02 实机反馈）。改成 60 s：
 *  最后一句一直留着，直到下一句把它顶成"上一句"。 */
#define APP_UI_SUB_HOLD_MS 60000

/* UI 控制器状态。生产者是 refresh_tick（GSP 渲染任务），
 * 缓存字段的作用是"屏上已经是这个值就别再入队"，省渲染队列。 */
struct app_ui {
    esp_gsp_handle_t ui;
    app_ui_telemetry_fn source;
    void *source_ctx;
    app_ui_pair_fn pair_fn;
    void *pair_ctx;
    void *timer;
    app_ui_telemetry_t latest;   /* last pulled values, for app_ui_read */
    uint8_t bar_pct;             /* decayed level actually on screen */
    uint32_t tick;               /* 刷新计数 */
    bool diag_open;
    /* container 的 bg_color 未必算 GSP 的 "canonical color property"，
     * 运行时改色可能直接返回错误。探一次不行就永久停手，别每 100 ms 白试。 */
    bool conn_dot_ok;
    uint32_t shown_seg;          /* 屏上这一句的段号 */
    uint32_t shown_tx;           /* 诊断页缓存，避免每 tick 重发 */
    uint32_t shown_rtt;
    char status[32];
    char conn[24];
    uint32_t conn_dot;           /* 上次写进状态灯的颜色 */
    char chip_a[24];             /* 方向按钮文字，避免重复入队重绘 */
    char prev_src[APP_UI_SUB_SRC_MAX];  /* 上一句原文，段号变化时滚动 */
    char cur_src[APP_UI_SUB_SRC_MAX];
    esp_gsp_err_t last_error;
};

static void remember_error(struct app_ui *state, esp_gsp_err_t err)
{
    if (err != ESP_GSP_OK) {
        state->last_error = err;
    }
}

/** 语言对 id 压成两字短标签："zh:fr" → "中法"。认不出的返回空串，
 *  由调用方决定留着场景里的默认文字还是不管。 */
static const char *pair_short(const char *id)
{
    if (!id || id[0] == '\0') {
        return "";
    }
    static const struct { const char *id; const char *label; } k_short[] = {
        {"zh:en", "中英"}, {"zh:ja", "中日"}, {"zh:ko", "中韩"},
        {"zh:fr", "中法"}, {"zh:es", "中西"}, {"zh:pl", "中波"},
        {"zh:yue", "普粤"}, {"yue:zh", "粤普"},
    };
    for (size_t i = 0; i < sizeof(k_short) / sizeof(k_short[0]); i++) {
        if (strcmp(k_short[i].id, id) == 0) {
            return k_short[i].label;
        }
    }
    return "";
}

/* ---- 状态文字 ------------------------------------------------------ */

/** 中文状态串。字必须都在 main.json 里 status 的 font_charset 内，否则屏上是空白。 */
static void format_status(char *buf, size_t len, const app_ui_telemetry_t *t)
{
    if (t->error_code != 0) {
        snprintf(buf, len, "音频故障");
        return;
    }
    if (!t->audio_ok) {
        snprintf(buf, len, "音频未就绪");
        return;
    }
    /* 先报链路，再报音频相位：断链时电平条静止跟麦克风没关系。
     * Wi-Fi 未拿到 IP 时先说网络——这时"正在连中继"是假象，中继根本没机会被连。 */
    if (!t->net_ready) {
        snprintf(buf, len, "网络未连接");
        return;
    }
    switch (t->link) {
    case 0:
        snprintf(buf, len, "中继未连接");
        return;
    case 1:
        /* 「连接中」三个字让人分不清通没通（2026-12-02 用户反馈），
         * 改成"正在连中继"——明确表达"还没通、在努力"。 */
        snprintf(buf, len, "正在连中继");
        return;
    case 3:
        snprintf(buf, len, "中继连接失败");
        return;
    default:
        break;
    }
    /* 半双工三态，这是用户唯一能判断"现在轮到谁说话"的地方：
     *   · 正在听：可以说话
     *   · 识别翻译中：中继已收下这一段，正在跑识别和翻译（麦克风其实还开着，
     *     但用户在这 2~3 s 里看不到任何反馈，不说清楚就会以为系统没在听）
     *   · 正在播报：喇叭在响，这时说话会被闸门丢掉 */
    if (t->mode == 2) {
        snprintf(buf, len, "正在播报");
    } else if (t->thinking) {
        snprintf(buf, len, "识别翻译中");
    } else if (t->mode == 1) {
        snprintf(buf, len, "正在听");
    } else {
        snprintf(buf, len, "准备中，请说话");
    }
}

/** 右上角链路状态。字必须都在 conn_text 的 font_charset 内。 */
static const char *format_conn(const app_ui_telemetry_t *t)
{
    switch (t->link) {
    case 2:
        return "已连接";
    case 1:
        return "正在连接";
    case 3:
        return "连接失败";
    default:
        return "未连接";
    }
}

/** 链路状态灯的颜色。光用文字说"连接中"用户分不出通没通，
 * 加一个颜色点做到一眼可辨：绿=通、黄=在连、红=连不上、灰=没启用。 */
static uint32_t format_conn_dot(const app_ui_telemetry_t *t)
{
    switch (t->link) {
    case 2:
        return 0x3DDC97u; /* 绿 */
    case 1:
        return 0xF2C14Eu; /* 黄 */
    case 3:
        return 0xE5533Du; /* 红 */
    default:
        return 0x5A6473u; /* 灰 */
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
 * 三行 38 列约装 114 列，覆盖中继侧 120 字符的上限；真超长就交给 label 的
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

/** 段号一变就把当前原文滚成"上一句"。返回是否有新的一句。 */
static bool roll_previous(struct app_ui *state, const app_ui_telemetry_t *t)
{
    if (t->sub_segments == state->shown_seg) {
        return false;
    }
    state->shown_seg = t->sub_segments;
    if (state->cur_src[0] != '\0' && t->sub_segments != 0) {
        memcpy(state->prev_src, state->cur_src, sizeof(state->prev_src));
    }
    copy_utf8(state->cur_src, sizeof(state->cur_src), t->sub_src, strlen(t->sub_src));
    return true;
}

/* 字幕三层：上一句（暗小）/ 当前原文（中灰）/ 当前译文三行（亮大）。 */
static void paint_subtitle(struct app_ui *state, const app_ui_telemetry_t *t)
{
    char prev[APP_UI_SUB_SRC_MAX] = "";
    char src[APP_UI_SUB_SRC_MAX] = "";
    char dst[APP_UI_SUB_LINES][APP_UI_SUB_DST_MAX];
    for (int i = 0; i < APP_UI_SUB_LINES; i++) {
        dst[i][0] = '\0';
    }

    const bool fresh = roll_previous(state, t);
    const bool live = t->sub_segments > 0 && t->sub_age_ms <= APP_UI_SUB_HOLD_MS;

    if (live) {
        copy_utf8(src, sizeof(src), state->cur_src, strlen(state->cur_src));
        copy_utf8(prev, sizeof(prev), state->prev_src, strlen(state->prev_src));
        split_lines(t->sub_dst, dst);
    } else if (!fresh) {
        /* 没有新段又没有可显示的，说明超时了：清屏，但保留上一句。 */
        copy_utf8(prev, sizeof(prev), state->prev_src, strlen(state->prev_src));
    }

    remember_error(state, gsp_interp_sub_prev_set_text(state->ui, prev));
    remember_error(state, gsp_interp_sub_src_set_text(state->ui, src));
    remember_error(state, gsp_interp_sub_dst1_set_text(state->ui, dst[0]));
    remember_error(state, gsp_interp_sub_dst2_set_text(state->ui, dst[1]));
    remember_error(state, gsp_interp_sub_dst3_set_text(state->ui, dst[2]));

    /* 原来这里有一句独立的"准备中，请说话"和三条呼吸点，位置在 y=248——正好
     * 压在译文第一行上（2026-12-02 反馈"影响观看译文"）。现在整块删掉，
     * 待机提示改由底部状态栏（status）承载，字幕区 248~382 全部让给译文。 */
}

/** 诊断页四项。只在页面打开时才刷新，省下每 tick 的渲染队列开销。 */
static void paint_diag(struct app_ui *state, const app_ui_telemetry_t *t)
{
    char buf[40];

    if (t->peak == 0) {
        snprintf(buf, sizeof(buf), "--- dB");
    } else {
        const float dbfs = 20.0f * log10f((float)t->peak / APP_UI_PEAK_FULL);
        snprintf(buf, sizeof(buf), "%.1f dB", (double)dbfs);
    }
    remember_error(state, gsp_interp_d_peak_set_text(state->ui, buf));

    snprintf(buf, sizeof(buf), "%u Hz", (unsigned)t->sample_rate_hz);
    remember_error(state, gsp_interp_d_rate_set_text(state->ui, buf));

    snprintf(buf, sizeof(buf), "%u B", (unsigned)t->block_bytes);
    remember_error(state, gsp_interp_d_buf_set_text(state->ui, buf));

    snprintf(buf, sizeof(buf), "%u 毫秒", (unsigned)t->rtt_ms);
    remember_error(state, gsp_interp_d_rtt_set_text(state->ui, buf));

    if (t->tx_frames != state->shown_tx || t->drops != state->shown_rtt) {
        snprintf(buf, sizeof(buf), "发送帧 %u  丢帧 %u", (unsigned)t->tx_frames,
                 (unsigned)t->drops);
        if (gsp_interp_d_tx_set_text(state->ui, buf) == ESP_GSP_OK) {
            state->shown_tx = t->tx_frames;
            state->shown_rtt = t->drops;
        }
    }
}

static void paint(struct app_ui *state, const app_ui_telemetry_t *t)
{
    char buf[32];

    state->tick += 1;

    if (t->level_pct >= state->bar_pct) {
        state->bar_pct = t->level_pct;
    } else {
        state->bar_pct = (uint8_t)(((uint32_t)state->bar_pct *
                                        (APP_UI_DECAY_DIV - 1) +
                                    t->level_pct) /
                                   APP_UI_DECAY_DIV);
    }
    remember_error(state, gsp_interp_level_set_value(state->ui, state->bar_pct));

    /* 方向按钮：整个语言对压成两个字（"zh:fr" → "中法"），选中哪个显示哪个。
     * 用户 2026-12-02 定的：主界面只留一个提示按钮就够了，两个字本身
     * 就代表"中法互译"，不需要再拿两个胶囊和一个箭头去拼意思。
     * 🔴 查不到就**什么都别写**，留着场景里烤进去的默认文字，
     * 别推空串上去把按钮写成空白（那是上一版"看不到语言"的根因）。 */
    const char *pair_lbl = pair_short(t->pair_id);
    if (pair_lbl[0] != '\0' && strcmp(state->chip_a, pair_lbl) != 0) {
        /* 🔴 必须走 gsp_interp_chip_src_set_text()：这个按钮在 main.json 里是
         * button，button 同时有可动态的 bg_color 和 text，只写 "bind" 是歧义的，
         * gspc 不会给它生成 text 属性 bind（生成的头里没有 GSP_OBJ_CHIP_SRC_TEXT），
         * 于是 esp_gsp_component_set_text() 每帧都返回非 OK，而这里只在成功时
         * 才记 chip_a——结果是永远重试、永远失败，按钮就一直停在场景里烤进去的
         * "中英"。2026-12-02 实机就是这个症状。修法是在 main.json 里补
         * "bind":"chip_src_text" + "bind_target":"text"。 */
        const esp_gsp_err_t chip_err = gsp_interp_chip_src_set_text(state->ui, pair_lbl);
        if (chip_err == ESP_GSP_OK) {
            snprintf(state->chip_a, sizeof(state->chip_a), "%s", pair_lbl);
        } else {
            ESP_LOGW(APP_UI_TAG, "chip text '%s' rejected (0x%x)", pair_lbl, chip_err);
        }
    }

    const char *conn = format_conn(t);
    const uint32_t dot = format_conn_dot(t);
    if (state->conn_dot_ok && state->conn_dot != dot) {
        /* 同 chip_src 一个坑：container 只写 "bind" 也不够——它同时有
         * bg_color 和 text 家族，必须 "bind_target":"color" 才会生成颜色属性
         * bind（GSP_OBJ_CONN_DOT_COLOR）。之前缺这一条，改色每帧被拒，
         * 于是在「已连接」旁边一直挂一个灰点，自相矛盾。 */
        if (gsp_interp_conn_dot_set_color_rgb888(state->ui, dot) == ESP_GSP_OK) {
            state->conn_dot = dot;
        } else {
            state->conn_dot_ok = false;
            ESP_LOGW(APP_UI_TAG, "conn_dot recolor unavailable; text only");
        }
    }
    if (strcmp(state->conn, conn) != 0) {
        if (gsp_interp_conn_text_set_text(state->ui, conn) == ESP_GSP_OK) {
            snprintf(state->conn, sizeof(state->conn), "%s", conn);
        }
    }

    format_status(buf, sizeof(buf), t);
    if (strcmp(state->status, buf) != 0) {
        if (gsp_interp_status_set_text(state->ui, buf) == ESP_GSP_OK) {
            snprintf(state->status, sizeof(state->status), "%s", buf);
        }
    }

    if (!state->diag_open) {
        paint_subtitle(state, t);
    } else {
        paint_diag(state, t);
    }
    state->latest = *t;
}

/* ---- 事件 ---------------------------------------------------------- */

/* 诊断页开合。开着的时候顺手把语言抽屉收掉，否则两个浮层叠在一起。 */
static void set_diag(struct app_ui *state, esp_gsp_handle_t ui, bool open)
{
    state->diag_open = open;
    remember_error(state, esp_gsp_component_set_visible(
                               ui, GSP_INTERP_OBJ_KEY_DIAG, open));
    if (open) {
        remember_error(state, esp_gsp_drawer_close(
                                   ui, GSP_INTERP_OBJ_KEY_LANG_DRAWER, true));
    }
}

static const struct {
    bool (*match)(const esp_gsp_event_t *event);
    const char *pair_id;
} k_picks[] = {
    {gsp_interp_event_is_pick_zh_en, "zh:en"},
    {gsp_interp_event_is_pick_zh_ja, "zh:ja"},
    {gsp_interp_event_is_pick_zh_ko, "zh:ko"},
    {gsp_interp_event_is_pick_zh_fr, "zh:fr"},
    {gsp_interp_event_is_pick_zh_es, "zh:es"},
    {gsp_interp_event_is_pick_zh_pl, "zh:pl"},
    {gsp_interp_event_is_pick_zh_yue, "zh:yue"},
    {gsp_interp_event_is_pick_yue_zh, "yue:zh"},
};

static void on_ui_event(esp_gsp_handle_t ui, const esp_gsp_event_t *event, void *ctx)
{
    struct app_ui *state = ctx;
    if (!event || event->type != ESP_GSP_EVENT_CALL) {
        return;
    }

    /* 长按左上角品牌名进出诊断页。 */
    if (gsp_interp_event_is_diag_hold(event)) {
        set_diag(state, ui, !state->diag_open);
        return;
    }
    /* 诊断页里的「返回」按钮。留着它是因为诊断页是全屏容器且盖在品牌名之上，
     * 有些触摸栈下压在底下的 label 收不到长按——那样就出不来了。 */
    if (gsp_interp_event_is_diag_exit(event)) {
        set_diag(state, ui, false);
        return;
    }

    for (size_t i = 0; i < sizeof(k_picks) / sizeof(k_picks[0]); i++) {
        if (!k_picks[i].match(event)) {
            continue;
        }
        /* 选完就收抽屉，让用户马上看到新方向。中继的 pair_ack 回来后会覆盖
         * pair_id，所以这里只做乐观切换，不自己改屏上文字。 */
        remember_error(state, esp_gsp_drawer_close(
                                   ui, GSP_INTERP_OBJ_KEY_LANG_DRAWER, true));
        if (state->pair_fn) {
            state->pair_fn(state->pair_ctx, k_picks[i].pair_id);
        }
        return;
    }
}

/* ---- 生命周期 ------------------------------------------------------ */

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

esp_gsp_err_t app_ui_set_pair_handler(app_ui_handle_t handle, app_ui_pair_fn fn,
                                      void *ctx)
{
    if (!handle) {
        return ESP_GSP_ERR_INVALID_ARG;
    }
    handle->pair_fn = fn;
    handle->pair_ctx = ctx;
    return ESP_GSP_OK;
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
    state->conn_dot_ok = true;    /* 同上 */
    /* 缓存里塞一个不可能出现的值：否则"要显示的也是空串"时 strcmp 相等，
     * 首帧什么都不会写，场景里烤进去的示例文本会一直留在屏上。 */
    state->chip_a[0] = '\x01';
    state->conn[0] = '\x01';
    state->conn_dot = 0xFFFFFFFFu; /* 不是任何合法 RGB888，逼首帧写一次灯色 */
    state->status[0] = '\x01';

    /* Paint one frame before dispatch starts so the panel is never blank. */
    app_ui_telemetry_t initial = {0};
    if (src) {
        src(ctx, &initial);
    }
    paint(state, &initial);

    /* 🔴 首帧的单个 setter 失败不能让整个界面报废。
     * 2026-12-02 实机事故：paint() 里任何一个 setter 返回错误都会写进 last_error，
     * 而这里原来把 last_error 当致命错误往外抛，main 收到就 return——
     * 结果是屏幕永远停在场景烤进去的静态首帧（右上角一直"连接中"、字幕永远空、
     * 点了语言也不变），看起来像"界面卡死/点击无效"，实际是 UI 早退出了。
     * 现在只把错误码留着给诊断页看，刷新定时器照常起。 */
    esp_gsp_err_t err = esp_gsp_on_event(ui, on_ui_event, state);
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
