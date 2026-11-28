# app_session

会话层。当前只做一件事：**把中继送上来的字幕事件落成"最近一句"快照**，供 UI 拉取。

M1 的会话状态机（方向判定、半双工相位、上下行调度）在 M2 落在这个组件里；
在那之前它就是一块带锁的字幕缓冲，不要往里塞别的东西。

```c
app_session_handle_t session = NULL;
ESP_ERROR_CHECK(app_session_create(&session));
app_transport_set_downlink(link, on_audio, app_session_on_event, session);

app_session_subtitle_t sub;
app_session_read_subtitle(session, &sub);   /* UI 定时器里拉 */
```

## 职责边界

- 只解析 `{"t":"mt","src":...,"dst":...}`，其余事件（`hello_ack` / `status` / `error` /
  `empty`）原样忽略——它们是链路诊断，不是业务。
- **不碰 socket、不碰 UI 句柄、不做翻译或分句**。
- 不做超时决策：`age_ms` 只报「这一句是多久以前到的」，要不要清屏由 UI 决定。

## 为什么需要它（而不是写在 `main/`）

`main/` 只做组装。事件回调虽然只有一个函数指针，但它要解析 JSON、维护跨任务状态，
属于业务逻辑；按 `AGENTS.md` 的依赖方向，这层必须有自己的组件，`app_ui` 才能
"只订阅事件、不碰 socket"。

## 线程模型

| 方向 | 谁调用 | 上下文 |
|---|---|---|
| 写 | `app_session_on_event` | 链路任务（`net_task`，优先级 4） |
| 读 | `app_session_read_subtitle` | GSP 渲染任务的定时器回调 |

两边只交换 `src[96] + dst[160] + 计数`，用 `portMUX_TYPE` 自旋锁把 `memcpy` 包成
临界区（微秒级）。JSON 解析与 UTF-8 截断都在锁外完成，临界区里不调用任何可能阻塞的函数。

## 契约

- `APP_SESSION_SRC_MAX` / `DST_MAX` 是**字节**上限，不是字符数；截断按 UTF-8 码点边界，
  永远不会留下半个汉字（半个字在屏上是乱码方块，比少一个字更糟）。
- `\uXXXX` 与代理对会被解码：中继现在用 `ensure_ascii=False` 发原始 UTF-8，但换成
  `ensure_ascii=True` 或别的实现也不该炸。
- 事件里没有 `src`/`dst` 时不动快照（宁可留着上一句，也别把屏刷空）。
- `segments` 只增不减，用来区分"同一句被重绘"和"来了新的一句"。

## 资源归属

`app_session_destroy` 释放实例；调用前必须先摘掉链路回调（`app_transport_set_downlink`
传 NULL），否则链路任务可能踩到已释放内存。本工程不重启不销毁。
