# 贡献指南

先读 [`AGENTS.md`](AGENTS.md)（硬约束）和 [`docs/DEV-RULES.md`](docs/DEV-RULES.md)（工程规则）。
规则不理解就别猜，开 issue 问——比写错再改便宜得多。

## 参与方式

| 类型 | 要求 |
|---|---|
| Bug | 固件版本、提交号、复现步骤、期望 vs 实际、相关日志片段 |
| 新语种 | 按 `docs/LANGUAGE-PACK.md` 第 5 节的 10 步走，附 12 句评测数据 |
| 新后端（ASR/MT/TTS provider） | 只实现接口，不改设备固件；附延迟对比 |
| 协议改动 | 先开 RFC（`docs/rfc/`），合并后才允许改代码 |
| 文档 | 改完自查链接与命令是否可执行 |

## 流程

```sh
git clone <repo> && cd mosaico_interp
python -m venv .venv && .venv/Scripts/activate      # Linux/macOS: source .venv/bin/activate
python -m pip install -r tools/quality/requirements.txt
python -m pre_commit install

git checkout -b feat/short-slug
# ... 改代码 + 改文档 ...
python -m pre_commit run --all-files
git commit -s -m "transport: reject frames with payload_len above 1400"
```

- **`-s`（DCO sign-off）必须带**，表示你同意以 Apache-2.0 授权该贡献。
- 一个分支一件事；功能 / 重构 / 纯格式化分开提交。
- 提交信息：`<域>: <祈使句>`，正文说明"为什么"，不要复述 diff。

## PR 检查表（复制到 PR 描述里）

```markdown
### 改了什么
### 影响面（组件）
### 验证证据
- [ ] pre-commit 全绿
- [ ] idf.py build 通过（esp32s31）
- [ ] project sim --headless 通过
- [ ] 真机截图 / 交互记录（涉及 UI 时）
### 延迟（涉及音频/网络/模型时）
（贴上 docs/LANGUAGE-PACK.md 第 4.3 节模板的表格）
### 文档
- [ ] ARCHITECTURE.md 已同步（协议/状态机/预算有变时）
- [ ] 组件 README 已同步（契约有变时）
```

## 不允许的提交

- `build/`、`build-sim/`、`.venv/`、`managed_components/` 的产物。
- 模型权重、测试音频原件、>5 MiB 的二进制。
- 任何密钥、token、内网地址、真实客户数据（见 CHARTER 第 4 节）。
- 未经确认的 UI 设计代码（设计稿必须先确认）。
- 顺手大规模重排格式（会让 review 失效，单独提 PR）。

## 行为准则

对事不对人。技术分歧用数据和引用说话：延迟、错误率、协议兼容性。
不接受"我觉得更快"这类结论，也不接受对第三方项目的人身评价。
