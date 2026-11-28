# mosaico_interp — 开发规则（AI 与人类贡献者共同遵守）

掌上双向同声传译终端：中⇄英、中⇄日。设备端只做"采集 + 传输 + 显示 + 播放"，
识别 / 翻译 / 合成在中继端完成。

**动手前按顺序读**：本文件 → [`docs/CHARTER.md`](docs/CHARTER.md)（定位与许可）→
[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)（分层与协议）→
[`docs/DEV-RULES.md`](docs/DEV-RULES.md)（工程规则）→
[`docs/LANGUAGE-PACK.md`](docs/LANGUAGE-PACK.md)（语种扩展与评测）→
[`docs/SECURITY.md`](docs/SECURITY.md)（密钥与发布门禁，**发布前必读**）。

---

## 1. 硬约束（违反即打回，不接受"下次改"）

| # | 约束 | 原因 |
|---|---|---|
| 1 | ESP-IDF 固定 `7b9cc1ac79f865983f59bb8ff3ff43eb74ff1dbe`，目标 `esp32s31` | 跟随 master 会随机炸；本机工具链在 `C:\espm` |
| 2 | 设备操作**只**用 `python mosaico.py`（`recover` / `iris system-update` / `app-update` / `project sim`） | 直接 `idf.py flash` 会绕过兼容性校验，可能变砖 |
| 3 | 不改 `partitions.csv` 的分区布局 | 破坏 Recovery 与 OTA 契约 |
| 4 | 不直接改 `managed_components/`，需要改动就提 patch 走 `override_path` | 升级即丢失 |
| 5 | **设备端零密钥**：固件只存中继地址与可选配对口令；厂商 API key 一律留在中继、只从环境变量读。凭据禁止进源码、`sdkconfig`、日志、截图 | key 一旦进 Git 或固件 `.rodata` 就是永久泄露，`strings` 就能读出来 |
| 6 | `main/` 只做组装，不写业务逻辑 | 可测试性、可移植性 |
| 7 | 不新增跨模块 `extern` 全局；状态放组件私有 context，用 handle 传递 | 隐式依赖不可评审 |
| 8 | 高频路径（每帧音频）禁止 `malloc/free` | 堆碎片 + 抖动，直接毁延迟 |

---

## 2. 目录与依赖方向

```
main/                        组装根：boot_probe → nvs → ota_support → audio → transport → session → ui
components/
  app_config/                模板自带，复用（Vibe Mode 共享配置读取）
  app_display/               模板自带，BSP→GSP 显示策略
  app_audio/                 麦克风/喇叭、Opus 编解码、AEC 接口        ← 新增
  app_transport/             帧协议、TCP/WS、重连、背压                ← 新增
  app_session/               会话状态机、方向判定、上下行调度          ← 新增
  app_lang/                  语言包注册表 + 术语表                     ← 新增
  app_metrics/               延迟埋点（FTL / AL）                       ← 新增
  app_ui/                    GSP 场景 + 可移植 C 控制器 + host/ 适配   ← 由 app_hello 演进
```

**依赖方向单向、无环**：

```
main → app_session → app_transport → app_audio
     → app_session → app_lang
     → app_ui → app_display / ESP-GSP
     → app_config（各组件只读快照）
```

`app_ui` 不得依赖 `app_transport`（UI 只消费事件，不碰 socket）；`app_audio` 不得依赖
`app_session`。新增依赖必须在组件 `README.md` 里写明理由。

---

## 3. 写代码前的 10 条自检

1. 这个职责属于哪个组件？是否已有归属，避免新造平行实现。
2. 公共头是否只有 3 行以内注释（用途 + 前置条件）？详细契约是否写进组件 README？
3. 单位与范围是否标在字段旁（`sample_rate_hz`、`frame_ms`、`timeout_ms`）？
4. 失败路径是否可回滚？部分初始化的资源是否释放？
5. 谁拥有这块内存？谁释放？跨任务访问是否需要锁或单属主？
6. 栈上是否出现 >128 字节的局部聚合对象？（音频帧缓冲必须实例持有）
7. 是否有魔法数？是否该变成枚举或共享配置？
8. 是否在 UI 线程里做了网络 / 解码 / 阻塞调用？（禁止）
9. 日志里是否可能带出凭据、SSID、密钥、隐私文本？
10. 新增文件是否加了 `// SPDX-License-Identifier: Apache-2.0`？

---

## 4. 提交前门禁（缺一不可）

```sh
# 0) 密钥与内网信息扫描（提交前，必跑）
python tools/security/scan_secrets.py .

# 1) 格式与静态检查
python -m pre_commit run --all-files

# 2) 编译（固定 IDF、固定 target）
idf.py -C projects/mosaico_interp -D IDF_TARGET=esp32s31 build

# 3) 仿真冒烟（执行真实 C 回调）
python mosaico.py project sim --project projects/mosaico_interp --headless --duration 3

# 4) 真机（涉及音频/网络/屏幕时必做）
python mosaico.py iris system-update --project projects/mosaico_interp
```

**发布到乐鑫平台或推公开仓库前，额外一条（最容易漏、后果最重）：**

```sh
python tools/security/scan_secrets.py . --binary build/mosaico_interp.bin
```

规则与处置流程见 [`docs/SECURITY.md`](docs/SECURITY.md)。

涉及音频链路、网络、模型调用、UI 布局的改动，**还必须**附一份延迟实测
（模板见 `docs/LANGUAGE-PACK.md` 第 4 节）。没有数据的"应该更快了"不算证据。

---

## 5. Git 与协作

- 分支：`feat/<slug>`、`fix/<slug>`、`docs/<slug>`；一个分支一件事。
- 提交：功能、重构、纯格式化**分开提交**；提交信息用祈使句，说明"为什么"。
- 不提交：`build/`、`build-sim/`、`.venv/`、模型权重、测试音频原件（>5 MiB 一律拒绝）。
- PR 必填：改动摘要 / 影响面（组件列表）/ 验证证据（命令 + 输出或截图）/ 延迟数据。
- 不做商用，但**不排斥他人使用**：许可证与边界见 `docs/CHARTER.md`。

---

## 6. 遇到这些情况先停下来问

- 需要修改分区表、Recovery 契约或公共 ABI。
- 需要新增第三方组件（含许可证检查）。
- 需要在设备端引入模型、字体、音频资源（体积与 PSRAM 预算）。
- 设计尚未确认就要写 UI 代码（**设计必须先出稿确认**，见 DEV-RULES 第 6 节）。
- 发现现有实现与本文规则冲突（先改规则再改代码，或记录豁免理由）。
