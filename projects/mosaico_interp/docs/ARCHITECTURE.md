# 架构（ARCHITECTURE）

## 1. 一句话

设备是"耳朵和嘴"，中继是"大脑"。设备端只保证**采得准、传得快、显示清、播得顺**；
任何模型相关的逻辑都不许下沉到设备。

```
┌────────────── ESP-Mosaico (esp32s31) ──────────────┐        ┌──────── 中继 (PC / DGX) ────────┐
│                                                    │        │                                  │
│  ES8311 mic ──► app_audio ──► app_transport ────────┼──TCP──►│  ASR ──► MT ──► TTS              │
│                    │            （帧协议 v1）       │        │  (SenseVoice) (LLM) (CosyVoice)  │
│                    ▼                                │        │      │        │        │         │
│                 AEC ref ◄───────────────────────────┼────────┼──────┴────────┴────────┘         │
│                                                    │        │  策略层：增量 / 断句 / 方向判定   │
│  app_session（状态机）──► app_ui ──► GSP 480×480    │◄──TCP──│                                  │
│         │                                           │ 音频+  │                                  │
│         └──► app_metrics（FTL / AL）                │ 事件   │                                  │
│  speaker ◄── app_audio ◄───────────────────────────┼────────┘                                  │
└────────────────────────────────────────────────────┘        └──────────────────────────────────┘
```

## 2. 组件职责与契约

| 组件 | 职责（只做这些） | 明确不做 | 依赖 |
|---|---|---|---|
| `app_audio` | 初始化 codec、采集帧、播放帧、Opus 编解码、暴露 AEC 参考接口 | 不做网络、不做状态判断 | BSP / esp_codec_dev |
| `app_network` | 拉起 lwIP/Wi-Fi：`esp_netif_init` + STA 连接 + 断线重连 + 提供"有 IP"信号 | 不做业务连接、不做重试业务语义 | esp_wifi / esp_netif / `app_config` |
| `app_transport` | 帧编解码、连接生命周期、重连退避、背压与丢弃统计 | 不解析业务语义 | lwip / sockets / `app_network` |
| `app_session` | 会话状态机、方向判定（用 `app_lang`）、上下行调度、半双工/全双工切换 | 不碰 socket、不碰 UI 句柄 | `app_transport`、`app_lang` |
| `app_lang` | 语言包注册表（语言码、显示名、TTS 音色、ASR 语言码、术语表）、方向合法性校验 | 不做翻译 | 无 |
| `app_metrics` | 打点、滑窗统计、给 UI 提供"延迟 ms" | 不上传、不落盘 | esp_timer |
| `app_ui` | GSP 场景 + 可移植 C 控制器；订阅 session 事件渲染 | 不发网络请求、不做解码 | ESP-GSP、`app_display` |
| `app_config` | 读 Vibe Mode 共享配置（Wi-Fi / 中继地址 / 语言偏好） | 不缓存多份、不写回默认值 | 模板组件 |
| `app_display` | BSP→GSP 显示与触摸策略 | — | 模板组件 |

**每个组件的 `README.md` 必须包含**：职责、依赖、最小用法、线程模型（谁调用、在哪个任务）、
超时与错误契约、资源归属与释放时机。公共头注释只写"用途 + 前置条件"，≤3 行。

## 3. 任务模型（FreeRTOS）

| 任务 | 优先级 | 周期/触发 | 允许做的事 | 禁止 |
|---|---|---|---|---|
| `audio_task` | 高（12，实测值） | 40 ms 定时 | `codec_read` → 写 ring buffer | 网络、日志刷屏、内存分配 |
| `net_task`（`app_transport`，栈 8 KB，优先级 4） | 中（4） | 队列唤醒 / socket 可读 | 拨号、封帧、send、recv、解析、投事件队列 | 直接改 UI 对象、等 IP 之外的阻塞等待 |
| `ui_task` | 低（2） | GSP 主循环 | 消费事件队列 → 更新场景 | 任何阻塞/长耗时调用 |

- 跨任务只用 **FreeRTOS 队列**（事件）与 **单生产者/单消费者 ring buffer**（音频），
  不用共享可变结构 + mutex 的方式凑合。
- 事件队列深度 8，满了**丢最旧**并累加 `drop_events` 计数（宁可丢帧不阻塞音频）。
- 任何 `vTaskDelay` 在 `ui_task` 里不得超过 16 ms 一次。

## 4. 帧协议 v1（设备 ↔ 中继）

### 4.1 帧头（8 字节，大端）

```
 0        1        2        3        4        5        6        7
+--------+--------+--------+--------+--------+--------+--------+--------+
| magic  |  ver   |  type  | flags  |   payload_len (uint16)    |  seq   |
| 0x4D   | 0x01   |        |        |                           | uint16 |
+--------+--------+--------+--------+--------+--------+--------+--------+
| payload (0..1400 bytes)                                                |
```

- `payload_len ≤ 1400`：保证单帧不超 MTU，避免 IP 分片。
- `seq` 单调递增，回绕按 `uint16` 处理；用于丢帧检测与端到端延迟对齐。
- `flags`：`0x01` 关键帧 · `0x02` 语音段开始 · `0x04` 语音段结束 · `0x08` 本端已丢帧。

### 4.2 type 表

| type | 名称 | 方向 | payload |
|---|---|---|---|
| `0x01` | `AUDIO_UP` | 设备→中继 | PCM s16le 单声道 16 kHz（40 ms = 1280 B） |
| `0x02` | `AUDIO_DOWN_PCM` | 中继→设备 | PCM s16le，采样率由 `hello_ack` 约定 |
| `0x03` | `AUDIO_DOWN_STREAM` | 中继→设备 | 压缩音频块（MP3/Opus），**首包即可播** |
| `0x10` | `EVENT` | 双向 | UTF-8 JSON（见 4.3） |
| `0x11` | `METRICS` | 设备→中继 | JSON，延迟与丢弃计数 |

> v1 下行默认用 `0x03` 流式块。禁止"等整段合成完再下发"——那会白等 1–3 秒。

### 4.3 事件 JSON（最小集合）

```jsonc
// 设备 → 中继（连接后第一帧）
{"t":"hello","proto":1,"fw":"0.1.0","lang":["zh","en","ja"],"caps":{"opus":false,"aec":false}}

// 中继 → 设备
{"t":"hello_ack","proto":1,"session":"7f3a","down":{"codec":"mp3","sr":24000},
 "lang":{"from":"zh","to":"en"}}

// 中继 → 设备：增量字幕（关键！两段式）
{"t":"partial","stable":"今天我们要讨论","draft":"的是","from":"zh","to":"en"}

// 中继 → 设备：定稿（可覆盖此前 partial 的对应段）
{"t":"final","text":"今天我们要讨论的是产线节拍","mt":"Today we'll discuss line cycle time",
 "from":"zh","to":"en","ms":{"asr":210,"mt":330,"tts":140}}

// 中继 → 设备：状态
{"t":"status","net":"good","relay":"ok","backend":"local"}

// 任一方：错误
{"t":"error","code":"E_ASR_TIMEOUT","msg":"asr timeout 1200ms","retry":true}
```

**字幕渲染契约**：`stable` 用主色（亮），`draft` 用次级色（灰）。
收到 `final` 时整段替换，不允许在 UI 层做字符串 diff 猜测。

**M1 实际实现的事件集**（以代码为准，上面是设计目标）：

```jsonc
// 中继 → 设备：每断出一句就先发字幕，再发音频帧
{"t":"mt","seg":7,"src":"这个件的交期是下周五","dst":"The delivery date for this part is next Friday.",
 "from":"zh","to":"en","asr_ms":402,"mt_ms":318,"tts_ms":71}
// 中继 → 设备：断句点（设备侧用它算「说完 → 首帧译文」的真实延迟）
{"t":"status","seg":7,"frames":34}
// 中继 → 设备：这一句没识别出内容 / 流水线失败
{"t":"empty","seg":7}
{"t":"error","code":"pipeline","seg":7}
```

`partial`/`final` 的增量两段式要等 M3 的流式 ASR；M1 是「整句断好再翻」，所以一次到位。
设备只认 `mt`，其余事件记日志——**不要为了将来可能的字段提前在固件里挖坑**。

### 4.4 错误码

| code | 含义 | 设备行为 |
|---|---|---|
| `E_BAD_FRAME` | 帧头非法 / 长度越界 | 丢弃该帧，计数，连续 10 次断开重连 |
| `E_PROTO` | 版本不匹配 | 提示"中继版本过旧"，不重试 |
| `E_ASR_TIMEOUT` | 识别超时 | 屏显"网络慢"，继续听 |
| `E_MT_FAIL` | 翻译失败 | 只显示原文，不朗读 |
| `E_TTS_FAIL` | 合成失败 | 只显示译文，不朗读 |
| `E_BUSY` | 中继过载 | 退避 500 ms 重试 |

### 4.5 连接与背压

- 重连：退避 `1s → 2s → 4s → 8s`，上限 15 s，抖动 ±20%；连续 3 次失败进 `FAULT`。
- 上行 ring 容量 2 帧（3.2 KB），满则丢最旧并置 `flags=0x08`。
- 下行播放队列 3 帧，溢出丢弃并上报 `drop_down` 计数。
- 空闲 30 s 发一次 `hello` 保活；中继 60 s 无数据判死。

## 5. 会话状态机（`app_session`）

> **M1 现状**：这一节是 M2 的目标形态。M1 的 `app_session` 只有一件事——接 `mt` 事件、
> 存"最近一句字幕"（带锁快照，见 §9.1）。状态机、方向判定、上下行调度都还没写；
> 屏上的状态文案目前由 `app_ui` 直接按音频相位 + 链路状态拼出来。

```
BOOT ─► IDLE ─► CONNECTING ─► LISTENING ⇄ TRANSLATING ─► SPEAKING ─┐
         ▲            │              ▲                              │
         │            ▼              └──────────────────────────────┘
         └──── RECONNECTING ◄── FAULT
```

| 状态 | 屏幕表现 | 允许的上行 |
|---|---|---|
| `IDLE` | 「准备就绪」大字 + 提示 | 无 |
| `CONNECTING` | 顶栏「连接中」，无电平条 | 无 |
| `LISTENING` | 电平条跳动，原文灰字增量出现 | 有 |
| `TRANSLATING` | 译文区出现 `draft` 灰字 | 有（可继续说话） |
| `SPEAKING` | 播放中标识，译文转亮 | **v1 无**（半双工）；v2 有（AEC） |
| `RECONNECTING` | 顶栏「重连中 3s」 | 无 |
| `FAULT` | 「检查中继」+ 错误码 | 无 |

状态迁移只能在 `app_session` 内部发生；UI 只订阅，不反向驱动状态（除用户按键：切换语种、重连）。

## 6. 双通道识别（中继侧策略，设备只需兼容）

| 通道 | 模型 | 用途 | 特点 |
|---|---|---|---|
| 快通道 | SenseVoice-Small | 出 `partial` 字幕、判语种 | 非自回归，CPU 也 17× 实时 |
| 准通道 | whisper / Fun-ASR-Nano | 段末回填 `final` | 上下文纠错，慢但准 |

设备端规则：`partial` 永远可被后续 `final` 覆盖；UI 不得因此产生闪烁（同段替换要平滑）。

## 7. 回声消除（AEC）路线

- **v1（先做）**：半双工——`SPEAKING` 期间停上行，说完 200 ms 后恢复。代价是"不能插话"。
- **v2（M4）**：全双工——设备把"正在播放的音频"作为参考信号随上行发给中继，
  由中继侧做 AEC（esp-sr 的 AEC 需要双通道，中继侧更省设备算力）。
  协议预留：`hello.caps.aec`、`AUDIO_UP` 的 `flags` 增加参考通道标记。

## 8. 四个扩展点（加功能不改主干）

| 扩展点 | 加什么 | 不改什么 |
|---|---|---|
| **语言包**（`app_lang`） | 新增一个 `lang_pack` 条目 + JSON 元数据 | 状态机、协议、UI 布局 |
| **后端 provider**（中继） | `asr/` `mt/` `tts/` 各实现一个接口 | 设备固件一行不改 |
| **传输**（`app_transport`） | TCP v1 → WebSocket / QUIC | `app_session`、UI |
| **屏幕场景**（`app_ui`） | 新增 GSP 场景 JSON + 少量 C 回调 | 其它组件 |

## 9. 资源预算（设备端，必须守住）

| 项 | 预算 | 说明 |
|---|---|---|
| 上行 ring | 2 × 1280 B = 2.5 KB | 内部 RAM |
| 下行播放队列 | 3 × 4 KB = 12 KB | 内部 RAM |
| 字幕文本缓冲 | 256 B（96 + 160） | `app_session` 里一份，锁保护；UI 侧再拷一份 |
| 事件帧缓冲 | 1 KB | `mt` 带原文 + 译文，512 B 会把译文截在半句 |
| 事件队列 | 8 × 64 B = 512 B | 结构体传值 |
| **GSP 字体资源** | **780 KB / 1 MiB** | 中文字形是构建期烘的位图，落 `ui_apps` 分区，**不占 RAM** |
| GSP 场景与字体 | PSRAM | 不进内部 RAM |
| 任务栈 | audio 4 KB / tx 4 KB / rx 6 KB / ui 8 KB | 超了要给出理由 |

`ui_apps` 分区只有 1 MiB 且**不可改**（`AGENTS.md` 硬约束 3，OTA 契约的一部分），
2048 个高频汉字（18 px，8 位反锯齿，324 B/字）已经吃掉 780 KB，余量 263 KB。
加字、加字号前先算账：字号 n 的一个汉字约 n² 字节。详见 [`tools/fonts/README.md`](../tools/fonts/README.md)。

## 9.1 屏显字幕的数据通路

```
中继 worker_loop          设备
  mt 事件 ──TCP帧(0x10)──► app_transport.dispatch_frame
                              │ 拷到 event_text 并补 NUL
                              ▼
                          app_session_on_event    ← 解析 JSON、UTF-8 截断（锁外）
                              │ 只取 src/dst，写进带锁快照
                              ▼
                          app_session_read_subtitle  ← UI 定时器 100 ms 拉一次
                              ▼
                          app_ui.paint → split_two_lines → gsp_interp_sub_*_set_text
```

- **为什么不让 `app_transport` 解析**：传输层"不解析业务语义"（§2），事件对它是黑盒字节。
- **为什么不让 `app_ui` 存**：UI 只订阅、不存业务状态；否则 M2 加状态机时字幕会有两份真源。
- **文案只在变化时写**：`set_text` 会入队重绘，100 ms 一次的节拍上重复写同一句话是纯浪费。
- 字幕 8 s 没有更新自动清屏（`APP_UI_SUB_HOLD_MS`），避免把上一句当成这一句。

### 9.2 屏上能放多少字

| 位置 | 容量 | 依据 |
|---|---|---|
| 原文（1 行） | 约 21 个汉字 | 384 px / 18 px |
| 译文（2 行） | 约 84 个西文字符（42 列 × 2） | 同上，CJK 算 2 列 |
| 中继截断 | 120 字符 | 超过屏宽的部分设备显示不了，也避免事件帧撑过 1 KB |

超出就省略号。**不要把「显示不下」当成「识别错了」**——查一下 `src` 的实际长度再说。
行数上限只有 3 行是刻意留的：再多就得牺牲电平条或链路读数，而这两样在真机调试时更有用。

## 10. 延迟预算（设计目标）

| 环节 | 目标 | 实测口径 |
|---|---|---|
| 采集成帧 | 40 ms | 固定帧长 |
| 上行传输（局域网） | ≤ 20 ms | 中继收帧时间戳 |
| ASR（快通道） | ≤ 250 ms | 中继内部打点 |
| MT | ≤ 350 ms | 中继内部打点 |
| TTS 首包 | ≤ 150 ms | 中继内部打点 |
| 下行 + 起播 | ≤ 150 ms | 设备侧 `esp_timer` |
| **首字延迟 FTL** | **≤ 1.2 s** | 人声起点 → 首个译文字符上屏 |
| **首次出声 ETTFS** | **≤ 1.5 s** | 人声起点 → 喇叭首个音频块 |

超出预算必须写进 PR 说明，不允许"悄悄变慢"。

## 11. 板级实测差异（S31-Mosaico + ES8311）

以下全部是上机实测结论，不是推测。改音频代码前先读完本节，能省掉几小时。

### 11.1 PA 使能必须手动拉高，且回读不可信

`es8311_pa_power(ES_PA_ENABLE)` 走过之后，`gpio_get_level(BSP_AUDIO_PA_CTRL = GPIO_NUM_45)`
**仍然返回 0**；再执行 `gpio_set_direction(45, OUTPUT)` + `gpio_set_level(45, 1)`，
**回读还是 0**——但从那一刻起喇叭真的出声了。

> 结论：PA 引脚写入生效、回读失真。**判断是否出声只能靠听，不能靠 `gpio_get_level`。**
> `app_audio` 在 codec open 之后无条件补一次拉高，不要删。

### 11.2 codec 引用计数会跳过 `es8311_open()`

`es8311_codec_new()` 内部按 `CODEC_REF_STAGE_OPEN` 计数，只有 `open_cnt == 1` 才执行
`es8311_open()`（DAC 上电、`REG0D=0xFA`、ref44 等）。第二个实例（喇叭）拿到 `open_cnt = 2`，
只打印 `Codec already opened, reusing (open_count=2)` 就返回，
**整个上电序列被跳过**。

> 结论：**先建麦克风、再建喇叭**这个顺序不能反；若出现"寄存器都对但没声"，
> 第一件事是查这行日志有没有出现。

### 11.3 音量是寄存器线性映射，不是百分比

`esp_codec_dev_set_out_vol()` 的 `vol_range` 是 `reg 0x00 → -95.5 dB`、`reg 0xFF → +32 dB`
的**线性映射**。所以：

| `out_volume` | 实测 `REG32` | 折算增益 |
|---|---|---|
| 40 | `0x8A` | **-26.5 dB**（几乎听不见） |
| 70 | `0xAD` | -9 dB |
| **88（M0 采用）** | `0xBA` | **-2.5 dB** |
| 100 | `0xFF` | +32 dB（满档） |

> 结论：40 不是"四成音量"而是 -26 dB。**70 以上每一点都是好几个 dB，别当滑块微调。**
> 需要更响优先加数字增益（`playback_gain`）+ 软膝限幅，而不是拧 `out_volume`。

### 11.4 麦克风是 L=R 重复的双声道帧

实测样本 `s=383,383,379,379` 成对相同 → I2S 帧对齐正确，
**做 16 kHz 单声道下行时直接取每对之一即可，不需要滤波或混音**。
`channels` 必须给 2（ES8311 从机按立体声帧解析，单槽位会错帧）。

### 11.5 I2S DMA 深度写死在 BSP 里，采样率决定容错余量

DMA 配置在 `i2s_chan_config_t`（`I2S_CHANNEL_DEFAULT_CONFIG` = **6 描述符 × 240 帧**），
由 BSP 的 `bsp_audio_init()` 内部创建，**`i2s_std_config_t` 管不到**。于是：

| 采样率 | 单描述符时长 | 总缓冲 | 后果 |
|---|---|---|---|
| 48 kHz | 5 ms | **30 ms** | 读任务被打断 30 ms 就静默溢出丢帧 |
| **16 kHz（M0 采用）** | 15 ms | **90 ms** | 容错三倍，且对齐中继的 16 kHz 格式 |

> 结论：**16 kHz 不只是省算力，是丢帧容错的硬需求。**
> 配套要求：`audio_task` 优先级 ≥ 12，采集内环里禁止 `ESP_LOGI`（一行 UART ≈ 4 ms）。

### 11.6 同腔无 AEC 的连续回环物理上不可用

连续回环（读→写）实测自激：`zcr = 4%`（约 1 kHz 纯音）、`rms ≈ 18600`、`peak ≈ 22500`，
**稳定十几秒不衰减**。ES8311 的 ALC 把幅度压在 22 k 左右，
永远够不到满幅保护阈值（30000）——反馈自愈逻辑形同虚设。

> 结论：**M0 与 v1 用半双工**（见 §7）：录 `capture_ms` → 整段播 → 再录，
> 麦克风与喇叭永不同时工作，物理上无法自激。
> **代价**：播放那段时间说的话不会被录到——连续说话超过段长必掉后半段。
> 这是形态约束，不是 bug；要"边听边说"只能等 v2 的中继侧 AEC。

半双工每轮的固定开销（越小越好，因为都是白丢的语音）：
`播放时长` + `settle 60 ms` + `排空 2 帧`。排空帧数按 DMA 深度算，不要凭感觉给大数。

## 12. 网络栈由谁拉起（M1 踩过的坑，必读）

**主应用里没有任何东西会替我们初始化 lwIP。**

Vibe / Recovery 镜像有一个 `factory_network` 组件，它会打印 `factory_network: factory
Wi-Fi connected: SSID=... IP=...`、跑 mDNS、跑 `vibe_update_check` —— 那些日志出现在
**恢复镜像**那一次启动里，主应用启动后一条都不会有。两条引导路径互不相干。

后果：主应用里第一次 `socket()` 会在 lwIP 内部断言：

```
assert failed: tcpip_send_msg_wait_sem  lwip/src/api/tcpip.c:454  (Invalid mbox)
```

`tcpip_mbox` 由 `tcpip_init()` 建立，而 `tcpip_init()` 由 `esp_netif_init()` 触发。
没跑过 `esp_netif_init()`，这个 mbox 就是 NULL，`lwip_socket()` →
`netconn_apimsg()` → `tcpip_send_msg_wait_sem()` 直接 `abort()`，
复位原因 `ESP_RST_PANIC`（4）。

框架自己的 `esp_iris_transport_tcp.c` 里写着同一件事：

```c
/* socket() asserts inside lwIP when tcpip_init has not run yet. */
err = esp_netif_init();
```

### 12.1 正确顺序

```c
esp_netif_init();                      /* 幂等；建立 tcpip 线程和 tcpip_mbox */
esp_event_loop_create_default();       /* 已建过会返回 ESP_ERR_INVALID_STATE，属正常 */
esp_netif_create_default_wifi_sta();
esp_wifi_init(&cfg);                   /* storage=RAM，凭据只认 NVS */
esp_wifi_set_mode(WIFI_MODE_STA);
esp_event_handler_instance_register(...) /* 必须在 esp_wifi_start() 之前 */
esp_wifi_set_config(WIFI_IF_STA, &cfg);
esp_wifi_start();
esp_wifi_set_ps(WIFI_PS_NONE);         /* 省电会带几百 ms 收包延迟，吃掉延迟预算 */
```

拿到 `IP_EVENT_STA_GOT_IP` 才允许拨号。`app_network` 提供
`app_network_wait_ip()`，`app_transport` 用它当拨号门 —— **没有 IP 绝不建 socket**。

### 12.2 排障手法（下次遇到 panic 直接用）

- **panic 正文进不了 `iris logs`**：panic handler 直接写 UART，绕过 esp_log 环形缓冲。
  所以先看 `esp_reset_reason()`：4=panic、5/6=看门狗、8=欠压。
- **抓正文用 coredump**，不要跟串口较劲：

  ```bash
  python mosaico.py iris crash --project projects/mosaico_interp \
      --archive --save-core projects/mosaico_interp/build/crash.bin
  export PATH="/c/espm/tools/riscv32-esp-elf-gdb/17.1_20260402/riscv32-esp-elf-gdb/bin:$PATH"
  "C:/espm/python_env/idf6.2_py3.11_env/Scripts/python.exe" \
      "C:/Users/38228/WorkBuddy/Claw/esp-idf-mosaico/components/espcoredump/espcoredump.py" \
      info_corefile -c build/crash.bin build/mosaico_interp.elf
  ```

  必须用 IDF 的 python 环境（否则 `ModuleNotFoundError: esp_core_dump`），
  且 GDB 要在 PATH 里（否则只打印半截）。
- **`RTC_NOINIT_ATTR` 打点**：panic 正文抓不到时，用保留内存记阶段号，下次启动打印
  （`app_transport` 的 `s_trace_stage` 就是这么定位到 `socket()` 这一句的）。
- **应用在崩溃循环时推不进去固件**：`system-update` 的 post-update 校验要求设备以
  正常角色起来，崩了就判 `got 'recovery'` 回滚。所以**先让应用别崩，再谈迭代**；
  `iris app-flash` 需要 UART/USB-Serial-JTAG 控制台，本板只暴露 USB 数据口，用不了。
- `idf.py build` 不能用：会绕过 mosaico 的 bootloader/分区设置，
  报 `Bootloader binary size 0x6120 too large`。只在想快速查语法时用 `idf.py app`。

### 12.3 实测数字（S31-Mosaico，Bona-Home）

| 指标 | 值 |
|---|---|
| `esp_netif_init` → 拿到 IP | 约 2 s（Vibe 镜像里是 5.6 s） |
| 上行帧率 / 带宽 | 25 帧/s、32 KB/s（16 kHz×2 B×40 ms） |
| 设备 → 168 中继首帧 hello | 拨号后 < 10 ms |
| 逐帧回显 RTT（`--mode echo`） | 40 ms（等于下行 pacing，符合预期） |
| 整句回显 RTT（`--mode echo-segment`） | 数百 ms 到 2 s，等于句长，**不是**链路 RTT |
