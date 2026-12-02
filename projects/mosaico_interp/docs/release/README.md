# 随身译 · 六语双向同传

一台放在桌面或握在手里的**双向语音同传终端**。你说中文，屏幕上出英文／日文／韩文／法文／西班牙文／波兰文并同步朗读；对方说其中任何一种，屏幕翻回中文。字幕和语音都在本机屏幕上，不用低头看手机。

面向的场景是车间和验货现场：外方工程师站在机床边上说话，噪声大、手上有油、腾不出手打字，而需要说清楚的是「公差超了 0.05」「这批要今天发走」这类一句话必须准的内容。

## 它做什么

- **八组方向**：中 ⇄ 英、中 ⇄ 日、中 ⇄ 韩、中 ⇄ 法、中 ⇄ 西、中 ⇄ 波，外加两条单向的 普 → 粤、粤 → 普。主界面只有一个方向按钮，写着当前是哪一对（选「中法」就显示中法），点开换。
- **双语字幕**：屏幕上半屏是上一句（淡显），下半屏是这一句的原文与译文，边说边出，不用等整句说完。
- **语音播报**：翻译结果直接朗读出来，音量够在机床边听清。
- **断句自动**：靠音量包络判断一句话说完了没有，不需要按键。
- **换网络自动找回**：换了 WiFi 连不上原来那台中继时，设备会在局域网里广播查找，找到就自己接上（约 20 秒内），不用重新烧固件。

## 它是怎么工作的

设备本身**不做识别也不做翻译**——ESP32-S31 跑不动这些模型。设备只负责三件事：采音、显示、播放。真正的计算在同一个局域网的一台 PC 上：

```
  设备                          中继 PC                        模型 / 云端
┌────────┐   16 kHz PCM    ┌──────────────┐   ┌─────────────────────────┐
│ 麦克风 │ ──────────────► │ VAD 断句      │──►│ 语音识别：DeepSeek / Groq│
│        │                 │ 自动增益      │   │   或本地 whisper        │
│ 屏幕   │ ◄────────────── │ 字幕/音频下发 │◄──│ 翻译：DeepSeek / 自建端点 │
│ 扬声器 │   MP3 + 字幕    └──────────────┘   │ 朗读：edge-tts / piper  │
└────────┘                                    └─────────────────────────┘
```

所以**必须有一台中继 PC**，设备单独是跑不起来的。这台 PC 可以是笔记本，也可以是一台带显卡或统一内存的机器。

但**识别和翻译都不必在本机跑**——两样都走同一把 DeepSeek key，中继只做断句、排队和转发。这一点决定了最低门槛：一台什么模型都没装的笔记本，填一个 key 就能用。

## 跑起来

### 1. 中继端

中继是一个 Python 程序，位于本仓库 `relay/` 目录。先确认依赖装好（`fastapi`/`uvicorn`、`httpx`、`edge-tts`，以及 `ffmpeg` 在 PATH 里）。识别和翻译都走云端时**不需要装任何模型**；只有要用本地识别才额外装 `faster-whisper`。

**第一次启动会弹一个设置窗口，只问一样东西：DeepSeek 的 API Key。**

```
DeepSeek API Key  ••••••••
翻译和语音识别都用这一把。没有就去 platform.deepseek.com 申请，充 10 元能用很久。

☐ 我自己有模型端点（本地模型 / 公司网关 / Groq / 其他）

                                  [测试连接] [保存并启动] [取消]
```

一把 key 同时管翻译和语音识别，粘贴进来点「保存并启动」就能用——**不装模型、不配地址、不管端口**。没有 key 先去 platform.deepseek.com 注册一个，充 10 元够说十几小时。

要是你已经有自己的模型（本机 vLLM / SGLang、公司网关、Groq、硅基流动……），勾上那个复选框，会展开端点地址、模型名、密钥，以及识别端的四个选项。默认路径和自定义路径互不干扰：不勾就完全用官方。

窗口里有「测试连接」，会真的发一次请求（翻译 1 token、识别 1 秒静音），**key 不对、地址不对、模型名不对都会当场报出来**，省得启动完才发现每句话都翻不出来。

勾了复选框之后，识别端四选一：

| 选择 | 要不要自己装东西 | 花费 |
| --- | --- | --- |
| **DeepSeek（默认）** | 不用，沿用同一把 key | ¥0.39/小时音频（五折价，原价 ¥0.78） |
| 本地模型 | 要，自己跑 `relay/asr_server.py`（装 faster-whisper，首次启动下模型） | 免费，吃本机 CPU/GPU |
| Groq | 不用，去 console.groq.com 免费申请 key | 有免费额度，够个人用 |
| 其他 OpenAI 兼容 | 不用 | 看你选的服务商 |

说多少秒就按多少秒计费，一小时对话大约四毛钱；一天聊满一小时，一个月十来块。

翻译按 token 计费，但一句话只有一两百 token，实测一小时连续对话约两三毛钱，比识别的语音费还低一档。同传要的是快，所以官方那条默认**关掉思考模式**（开着会让一句译文多等 0.8 秒、token 多花 7 倍）；想让它想，设 `MOSAICO_MT_THINKING=1`。

中/粤/英/日四种话云端都支持。DeepSeek 那条不给语言参数、靠它自己判，也**不接受术语表**，所以车间专有词的字错率会比本地那条高一点；Groq 和 OpenAI 兼容那条能吃术语表和语言参数，效果更接近本地。实测一段 5～7 秒的话，DeepSeek 转写耗时 0.8～1.1 秒，比本机 whisper-small 快三成左右。

云端自动判语种偶尔会跑偏（噪声里冒出日文），中继这边有一道护栏按「你选的语言 vs 回来的文字」比对，对不上就丢掉这一句，不往屏幕上送假字幕。

识别挂了只丢这一句（原因写进段日志），不会把会话打断。

设置存在 `~/.mosaico/config.json`，只在这台机器上，不上传、不进仓库。要改就重跑一次：

```bash
python relay/relay_server.py --setup
```

> 没有图形界面（比如在服务器上 ssh 跑）会自动退回命令行逐项问答；
> 完全没有交互终端（定时任务、systemd）则跳过向导、用默认值启动，不会卡住。

配置好之后正常启动：

```bash
python relay/relay_server.py --port 8780 --pairs "zh:en,zh:ja,zh:yue,yue:zh"
```

- `--pairs` 列出本次要开放的语言对；只写 `zh:en` 就只跑中英。
- 想临时换后端不改配置，用 `--mt official` 或环境变量 `MOSAICO_MT_MODE`——它们的优先级高于配置文件。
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
- **各语言的成熟度不一样，别一视同仁**：
  - 中／英／日 —— 最稳。长期用真实车间录音和新闻音源跑过，日语还专门做过领域提示词调优（术语字错率 9.0% → 3.4%）。
  - 韩／法／西／波 —— 四条是新增的，识别、翻译、朗读链路都通了（DeepSeek ASR 三到六条样本逐字一致，790~930 ms，和中文同一量级），但**真机语料还在积累**，专业术语建议当场核对。
  - 粤语 —— 最弱的一档：识别用的是普通话模型，粤语只能靠文本侧纠错，偶尔残留罗马化拼写。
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
- The device runs no models. A relay PC (Python, `relay/relay_server.py`) does VAD, speech recognition (DeepSeek / Groq / any OpenAI-compatible endpoint, or a local faster-whisper server), translation (DeepSeek by default, or any OpenAI-compatible endpoint) and text-to-speech.
- Both translation and speech recognition default to DeepSeek's API, so setup is a single API key and a fresh relay needs no local model at all. Thinking mode is disabled for translation (it would add ~0.8 s and 7x the output tokens per sentence). Local whisper / local LLM backends are still selectable under "I have my own model endpoint".
- The relay is discovered automatically over UDP broadcast when the compiled-in address is unreachable.
- Fully offline operation requires replacing the default `edge-tts` backend with a local one such as piper.
