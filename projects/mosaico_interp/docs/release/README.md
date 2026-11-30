# 随声译 · 中日粤英同传

一台放在桌面或握在手里的**双向语音同传终端**。你说中文，屏幕上出日文／英文并同步朗读；对方说日语、英语或粤语，屏幕翻回中文。字幕和语音都在本机屏幕上，不用低头看手机。

面向的场景是车间和验货现场：外方工程师站在机床边上说话，噪声大、手上有油、腾不出手打字，而需要说清楚的是「公差超了 0.05」「这批要今天发走」这类一句话必须准的内容。

## 它做什么

- **四档语言**：中 ⇄ 英、中 ⇄ 日、普 → 粤、粤 → 普。
- **双语字幕**：屏幕上半屏显示对方语言，下半屏显示我方语言，边说边出，不用等整句说完。
- **语音播报**：翻译结果直接朗读出来，音量够在机床边听清。
- **断句自动**：靠音量包络判断一句话说完了没有，不需要按键。
- **换网络自动找回**：换了 WiFi 连不上原来那台中继时，设备会在局域网里广播查找，找到就自己接上（约 20 秒内），不用重新烧固件。

## 它是怎么工作的

设备本身**不做识别也不做翻译**——ESP32-S31 跑不动这些模型。设备只负责三件事：采音、显示、播放。真正的计算在同一个局域网的一台 PC 上：

```
  设备                          中继 PC                        模型
┌────────┐   16 kHz PCM    ┌──────────────┐   ┌─────────────────────────┐
│ 麦克风 │ ──────────────► │ VAD 断句      │──►│ faster-whisper 语音识别  │
│        │                 │ 自动增益      │   │ Qwen 翻译               │
│ 屏幕   │ ◄────────────── │ 字幕/音频下发 │◄──│ edge-tts / piper 朗读    │
│ 扬声器 │   MP3 + 字幕    └──────────────┘   └─────────────────────────┘
└────────┘
```

所以**必须有一台中继 PC**，设备单独是跑不起来的。这台 PC 可以是笔记本，也可以是一台带显卡或统一内存的机器。

## 跑起来

### 1. 中继端

中继是一个 Python 程序，位于本仓库 `relay/` 目录。先确认依赖装好（`faster-whisper`、`fastapi`/`uvicorn`、`httpx`、`edge-tts`，以及 `ffmpeg` 在 PATH 里），然后：

```bash
python relay/relay_server.py --port 8780 --pairs "zh:en,zh:ja,zh:yue,yue:zh"
```

- `--pairs` 列出本次要开放的语言对；只写 `zh:en` 就只跑中英。
- 默认翻译后端是本机的 OpenAI 兼容服务（`127.0.0.1:8888`，模型名 `Qwen3.8-Flash-Next`）。要用云端 API 就切 `--mt official`，并把密钥放进 `relay/mt_secret.local` 或环境变量 `MOSAICO_MT_KEY`——**密钥永远不进仓库、不进发布包**。
- 中继会在 UDP 8781 上应答设备的广播查找；不想开就加 `--no-discovery`。

### 2. 设备端

设备连同一个 2.4 GHz WiFi 即可，屏幕上的语言对选择会直接告诉中继这一轮要翻哪两种语言。

这一版固件里没有写死任何中继地址：开机连两次不上就会在局域网里广播查找中继，找到自己接上（实测 20 秒内）。所以换路由器、换网段、中继换 IP 都不用重新烧固件。

如果所在网络的广播被隔离（部分企业 WiFi 是这种），把中继地址写进 `main/relay_config.local.h` 再重新编译烧录即可：

```c
#define APP_RELAY_HOST "192.168.1.50"
#define APP_RELAY_PORT 8780
```

## 已知限制

- **必须有中继 PC 在同一局域网**。设备不是独立翻译机。
- **离线只在识别和翻译这一段**。朗读默认用 edge-tts，需要外网；要完全离线可以换成 piper 本地模型。
- 长段落（连续说话十几秒不断句）偶尔会有 9~17 秒的延迟，短句通常在 2 秒内出字幕。
- 粤语是最弱的一档：识别用的是普通话模型，粤语只能靠文本侧纠错，偶尔残留罗马化拼写。中日英三档准确度明显更好。
- 方言、口音重的普通话、嘈杂环境下的远场拾音，都会明显掉点。

## 目录

| 路径 | 内容 |
| --- | --- |
| `relay/` | 中继：断句、识别、翻译、TTS、与设备通信 |
| `components/app_transport/` | 设备侧传输层：连接、重连、局域网发现 |
| `components/app_ui/` | 设备侧界面与字库 |
| `tools/security/scan_secrets.py` | 发布前密钥扫描 |

## English

**Pocket Interpreter** is a two-way speech interpretation terminal for factory floors and inspection sites. The handheld device captures audio, shows bilingual subtitles and plays back the translation; all recognition and translation run on a PC relay in the same LAN.

- Pairs: ZH ⇄ EN, ZH ⇄ JA, ZH → YUE, YUE → ZH.
- The device runs no models. A relay PC (Python, `relay/relay_server.py`) does VAD, speech recognition (faster-whisper), translation (any OpenAI-compatible endpoint) and text-to-speech.
- The relay is discovered automatically over UDP broadcast when the compiled-in address is unreachable.
- Fully offline operation requires replacing the default `edge-tts` backend with a local one such as piper.
