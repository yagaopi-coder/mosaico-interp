# mosaico_interp

**掌上双向同声传译终端**：说完一句中文，约 1 秒后听到英语或日语；屏幕同时显示原文与译文，
方向自动识别，不用手按"我说哪国话"。

- 硬件：ESP-Mosaico（`esp32s31`）+ 480×480 屏 + 麦克风/喇叭
- 方向：中⇄英、中⇄日（4 条，v1）
- 形态：设备端做"采集 + 传输 + 显示 + 播放"，识别/翻译/合成在中继端
- 许可：代码 Apache-2.0，文档 CC-BY-4.0，**不作为商业产品**（见 [`docs/CHARTER.md`](docs/CHARTER.md)）

> 状态：**M1 已完成并在用**（中⇄英、中⇄日；上行 Opus；真人语音与佩戴场景实测通过）。
> 详细踩坑与决策记录见 [`docs/PITFALLS.md`](docs/PITFALLS.md)——改动这块代码前建议先读。

## 实测延迟（143 段真机数据，2026-12-01）

从"说完最后一个字"到"听到译文"，由四段拼成：

| 环节 | P50 | P90 | 说明 |
|---|---|---|---|
| 断句静音确认 | 1000 ms | 1000 ms | `--silence-frames 25`（25 帧 × 40 ms） |
| ASR | 791 ms | 1139 ms | 云端 API |
| MT | 670 ms | 932 ms | 云端 API |
| TTS 首帧 | 930 ms | 1397 ms | 中文/日语 edge-tts；**英文本地 piper 仅 246~325 ms** |
| **合计** | **≈3.4 s** | | 字幕在 ≈2.5 s 上屏，观感好于该数字 |

⚠️ 读日志时注意：统计行里的 `tts=` 是**整句合成完**的时长，`first=` 才是用户等的那段。


## 为什么是这个架构

| 方案 | 延迟 | 中日/中韩 | 结论 |
|---|---|---|---|
| 端到端语音翻译模型 | 0.5–3 s | 基本不覆盖中日 | 不可用 |
| **流式级联**（ASR→MT→TTS + 增量策略） | 1–2 s | ✅ | **本项目** |
| 交传（等一句说完再翻） | 3–4 s | ✅ | 体验太差 |

级联的劣势是延迟，但延迟已经被三件事抵消：快通道 ASR（SenseVoice）、流式 TTS（CosyVoice）、
不再等句尾（增量策略）。设备端因此可以保持极薄——换模型、换后端都不用重烧固件。

## 目录

```
main/                组装根，只做初始化和依赖装配
components/
  app_config/        Vibe Mode 共享配置（模板自带）
  app_display/       BSP→GSP 显示策略（模板自带）
  app_audio/         采集/播放/编解码/AEC 参考          ← 待实现
  app_transport/     帧协议 v1、重连、背压              ← 待实现
  app_session/       会话状态机、方向调度               ← 待实现
  app_lang/          语言包注册表 + 术语表              ← 待实现
  app_metrics/       FTL / AL 打点                      ← 待实现
  app_ui/            GSP 场景 + 可移植 C 控制器         ← 由 app_hello 演进
docs/                规则与架构（先读这里）
```

## 快速开始

工作区根目录（`esp-mosaico-vibe`）执行：

```sh
# 1) 固定 IDF 提交，target esp32s31
git -C "$IDF_PATH" rev-parse HEAD    # 应为 7b9cc1ac79f865983f59bb8ff3ff43eb74ff1dbe

# 2) 解析依赖（不编译固件）
idf.py -C projects/mosaico_interp -D IDF_TARGET=esp32s31 reconfigure

# 3) 仿真预览（跑真实 C 回调）
python mosaico.py project sim --project projects/mosaico_interp --interactive

# 4) 装到设备（首次先 recover）
python mosaico.py recover
python mosaico.py iris system-update --project projects/mosaico_interp
```

> 设备操作**只走 `mosaico.py`**。不要 `idf.py flash`——那会绕过兼容性校验。

中继端（`relay/`，待建）负责 ASR→MT→TTS，通过 TCP 帧协议 v1 与设备通信，
协议见 [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) 第 4 节。

## 开发规则（必读）

| 文档 | 内容 |
|---|---|
| [`AGENTS.md`](AGENTS.md) | 硬约束、提交门禁、什么时候该停下来问 |
| [`docs/CHARTER.md`](docs/CHARTER.md) | 定位、许可、开源边界、不做的功能 |
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | 分层、组件契约、协议 v1、状态机、预算 |
| [`docs/DEV-RULES.md`](docs/DEV-RULES.md) | 命名、内存、并发、日志、UI、评审清单、CI |
| [`docs/LANGUAGE-PACK.md`](docs/LANGUAGE-PACK.md) | 加语种的 10 步、术语表、延迟评测模板 |
| [`docs/SECURITY.md`](docs/SECURITY.md) | 密钥怎么放、发布前扫什么 |

一句话概括规则：**模块单一职责、接口小而稳、高频路径零分配、设备操作只走 mosaico.py、
涉及延迟的改动必须附数据。**

## 提交

```sh
python -m venv .venv && .venv/Scripts/activate     # Windows
python -m pip install -r tools/quality/requirements.txt
python -m pre_commit install
python -m pre_commit run --all-files
```

贡献流程见 [`CONTRIBUTING.md`](CONTRIBUTING.md)。

## 密钥与隐私

**设备端零密钥。** 固件只保存中继地址（和可选的配对口令）；厂商 API key 留在中继，
只从环境变量读取（`api_key_env: "DEEPSEEK_API_KEY"`），永不写进源码、固件或日志。

发布到乐鑫平台前必跑两条扫描（源码 + 固件二进制）：

```sh
python tools/security/scan_secrets.py .
python tools/security/scan_secrets.py . --binary build/mosaico_interp.bin
```

细则与泄漏处置见 [`docs/SECURITY.md`](docs/SECURITY.md)。

## 致谢

架构与协议上的关键取舍，来自这些开源项目的公开经验：

- [SimulStreaming](https://github.com/ufal/SimulStreaming)（MIT）— 增量读写策略 AlignAtt / LocalAgreement
- [SenseVoice](https://github.com/FunAudioLLM/SenseVoice)（MIT）— 中英日韩 ASR 与语种识别
- [CosyVoice](https://github.com/FunAudioLLM/CosyVoice)（Apache-2.0）— 流式多语种 TTS
- [xiaozhi-esp32](https://github.com/78/xiaozhi-esp32)（MIT）— 设备端语音链路与协议形态

本项目不包含上述项目的代码与权重，仅借鉴公开的设计经验。

## 许可

代码 [Apache-2.0](LICENSE)，文档 CC-BY-4.0。
本项目**不作为商业产品**发布（作者立场），但欢迎任何人按许可使用、修改、分发。
