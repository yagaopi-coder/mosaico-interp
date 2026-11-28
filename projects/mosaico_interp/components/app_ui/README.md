# app_ui

把设备运行状态画到屏上。只依赖 ESP-GSP 公开 API 与 `ui/main.json` 生成的绑定，不引用
显示、BSP 或 `main`；场景与字体放在 `ui/`，桌面适配在 `host/`（ESP-IDF 构建不编译它）。

```c
app_ui_handle_t panel = NULL;
esp_gsp_err_t err = app_ui_create(ui, pull_telemetry, audio, &panel);
/* err == ESP_GSP_OK 时，ui 必须活到 panel 释放之后 */
```

## 职责边界

- 只做「数值 → 文案/电平」的渲染，**不读硬件、不做网络、不存业务状态**。
- 数值来自调用方注入的回调 `app_ui_telemetry_fn`，回调在 UI 定时器任务里被调用。
- 回调里只允许拷贝数值，禁止阻塞、禁止调用 GSP setter（会与渲染任务自锁）。
- 面板不拥有 `ui`，也不关闭它。

## 刷新节奏

- 内部 100 ms 定时器；电平条「上冲即时、回落每 tick 衰减 3/4」，约 2 s 见底。
- `frames`/`errors` 变化时才写文案，避免无意义的重绘入队。
- 创建时先画一帧再挂定时器，屏幕不会出现空帧。

## 改场景时的硬规则

1. `ui/main.json` 是唯一真源；改完必须重编，C 侧引用的 `gsp_interp_*` 名字由它生成。
2. 每个运行时要刷新的对象都要有 `name` + 同名 `bind`，否则不生成 setter。
3. 文案字符必须落在该 label 的 `font_charset` 里，否则运行时是空白：
   `status_val` 只允许 A-Z 0-9 空格 `-.:x`；`peak_val` 只允许数字、`-`、`.`、空格与
   `PEAK dB` 的字母；其余数字栏只含数字与必要单位。
4. 版式守住 R60 圆角安全区（四角半径 60 px），内容距边不小于 48 px。

## 字幕（`sub_zh` / `sub_en1` / `sub_en2`）

- 三行都是 18 px、`fonts/NotoSansSC-Regular.subset.ttf`、同一份 `font_charset_file`。
  **同一字体 + 同一字号 = 同一份字形资源**（`gspc` 按「字体文件 + 字号」烘一份 GFB），
  所以三行合起来只占一份约 780 KB，而不是三份。
- 中文字形是**构建期烘好的位图**，不是运行时查表：字符集之外的字在屏上是空白。
  语料与子集字体的生成见 [`tools/fonts/README.md`](../../tools/fonts/README.md)，
  **不要手工编辑 `fonts/zh_charset.txt`**（会和子集字体错位）。
- 一行原文 + 两行译文的分行在 C 侧做（`split_two_lines`）：按显示宽度断，优先退到空格，
  中文没有空格就硬断。**不要在 JSON 里写死换行**——运行时文本不走那个排版路径。
- 字幕超时（8 s 没有新的一句）自动清屏，避免把上一句当成这一句。

## 线程与生命周期

- `app_ui_create` 只能在启动任务里调用一次，不与 destroy 并发。
- 定时器回调由 GSP 渲染任务执行；`esp_gsp_timer_delete` 不等待在途回调，因此设备上
  面板与 UI 都活到重启为止。要加关机流程，先让派发静默（`esp_gsp_stop` + `esp_gsp_flush`）。
- `app_ui_destroy` 先删定时器再释放；删定时器失败则保留句柄以便重试。
- `app_ui_read` 只返回最近一次渲染的副本，供诊断使用，不分配、不加锁。
