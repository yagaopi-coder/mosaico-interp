# app_transport

设备 ↔ 中继的帧协议 v1（`docs/ARCHITECTURE.md` §4）：封帧/解帧、TCP 连接生命周期、
重连退避、发送背压、RTT 打点。**只做管道，不解析业务语义**（JSON 事件原样交给上层）。

依赖 `lwip`（socket / poll）、`esp_timer`（单调时钟）与 `app_network`（拨号门：
没有 IPv4 地址就绝不建 socket —— lwIP 的 `tcpip` 线程没起来时 `socket()` 会直接断言复位，
见 `docs/ARCHITECTURE.md` §12）。

```c
app_transport_config_t cfg;
app_transport_config_default(&cfg);
cfg.host = "relay.local";       /* 调用方持有，寿命长于句柄 */
cfg.port = 8780;

app_transport_handle_t link = NULL;
app_transport_create(&cfg, &link);
app_transport_set_downlink(link, on_pcm, on_event, ctx);   /* 必须在 start 之前 */
app_transport_start(link);
app_transport_send_audio(link, pcm_16k_mono, 1280);        /* 非阻塞 */
```

## 帧格式

8 字节大端帧头 `magic(0x4D) ver(1) type flags len_hi len_lo seq_hi seq_lo` + 载荷（≤1400 B）。
type/flag 常量见 `include/app_transport.h`，与 `relay/relay_server.py` 同一套编号。

## 线程模型

| 任务 | 优先级 | 干什么 |
|---|---|---|
| `app_transport` | 4 | connect / poll / 发送队列 / 收帧 / 重连 / 保活，单任务独占总线 |

- **单任务独占 socket**：不存在两个任务同时读写 fd 的情况，不需要额外锁保护 fd。
- `app_transport_send_audio()` 从音频任务调用，**只用 0 超时入队**，永不阻塞采集。
- 队列满：丢最旧、给新帧置 `FLAG_DROPPED`（§4.5），累计 `tx_dropped`。
- 下行回调在传输任务里同步执行，实现方必须**只投队列**（`app_audio_write_playback` 就是这样）。

## 四个暂存区为什么不能合并

`audio_scratch`（音频任务）/ `event_scratch`（任意任务）/ `net_scratch`（传输任务取队列）/
`drop_scratch`（队列满时接住被丢弃的帧）分属四个并发上下文，任何一个共用都会互相踩。
四个 × 1408 B ≈ 5.6 KB 内部 RAM，换来的是高频路径零动态分配（DEV-RULES §4）。

## 超时与错误契约

| 场景 | 行为 |
|---|---|
| DNS 解析失败 | 计一次失败，走退避 |
| connect 超时（默认 5 s） | 同上 |
| send 失败 / 对端关闭 | 关 socket，走退避，已入队未发出的帧计丢弃 |
| 帧头非法 | 累计 `bad_frames`，向后找 magic 重新同步，不断线 |
| 重连退避 | 1→2→4→8→15 s，±20% 抖动；连续 3 次失败置 `LINK_FAULT`（仍继续按上限重试） |
| 空闲保活 | 30 s 无发送则补发 `hello` |

## 已知限制

- 目前只支持 IPv4（`AF_INET`）与明文 TCP；TLS/WebSocket 属于扩展点（ARCHITECTURE §8）。
- 上行不做拥塞控制：队列满即丢最旧，宁可丢帧也不让采集卡住。
- `AUDIO_DOWN_STREAM`（压缩流）目前按 PCM 同路径交给上层，解码留给后续里程碑。
