# 文档索引

先读 [`../AGENTS.md`](../AGENTS.md) 的硬约束，再按任务选读：

| 文档 | 什么时候读 |
|---|---|
| [`CHARTER.md`](CHARTER.md) | 第一次参与、要决定许可证或功能边界时 |
| [`ARCHITECTURE.md`](ARCHITECTURE.md) | 动组件、动协议、动状态机之前 |
| [`DEV-RULES.md`](DEV-RULES.md) | 每次写代码之前；提 PR 之前对照评审清单 |
| [`LANGUAGE-PACK.md`](LANGUAGE-PACK.md) | 加语种、改术语表、做延迟评测时 |
| [`SECURITY.md`](SECURITY.md) | 碰配置/网络/发布时；**上传乐鑫平台或推公开仓库前必读** |
| [`PITFALLS.md`](PITFALLS.md) | **动固件上行/断句/TTS/中继之前必读**：花过时间才查清的现象，以及被实测推翻的旧判断 |
| [`samples/glossary.sample.json`](samples/glossary.sample.json) | 需要术语表格式样例时 |

## 约定

- 架构或协议的**事实性变更**，必须同一次提交里改文档（`ARCHITECTURE.md` 是唯一真源）。
- 规则类改动走 RFC：`docs/rfc/NNNN-<slug>.md`，合并后回写正式文档。
- 每份文档只讲一件事，超过 250 行就拆。
- 中文为主，术语保留英文原词（`frame`、`provider`、`backpressure`），不硬翻。
