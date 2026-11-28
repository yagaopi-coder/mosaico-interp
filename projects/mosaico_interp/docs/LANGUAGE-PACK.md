# 语种扩展与评测（LANGUAGE-PACK）

## 1. v1 方向矩阵

| from \ to | 中文 zh | 英语 en | 日语 ja |
|---|---|---|---|
| **中文 zh** | — | ✅ M1 | ✅ M2 |
| **英语 en** | ✅ M1 | — | ⛔ v1 不做 |
| **日语 ja** | ✅ M2 | ⛔ v1 不做 | — |

- **启用 4 条**：`zh→en`、`en→zh`、`zh→ja`、`ja→zh`。
- `en↔ja` 留位不实现：矩阵数据结构支持，`app_lang_is_supported()` 返回 false，
  UI 上不出现该方向，避免"能选但翻得烂"。
- 方向由 **ASR 返回的语种**决定，不由用户手选（用户可锁定，作为降级手段）。

## 2. 语言包数据结构

```c
// components/app_lang/include/app_lang.h
typedef struct {
    const char *id;             // "ja"，与 ASR 语言码一致
    const char *name_zh;        // "日语"
    const char *name_en;        // "Japanese"
    const char *tts_voice;      // 中继侧音色 id，语义由 provider 解释
    const char *font_face;      // GSP 场景里的字形族名
    const char *glossary_file;  // 术语表文件名，可为 NULL
    uint32_t    flags;          // APP_LANG_F_* 位标志
} app_lang_pack_t;
```

注册表是**静态数组**，编译期确定，运行时只读：

```c
static const app_lang_pack_t k_langs[] = {
    { .id = "zh", .name_zh = "中文", .name_en = "Chinese", .tts_voice = "zh_female_v1",
      .font_face = "noto_sc", .glossary_file = "glossary.zh.json" },
    { .id = "en", .name_zh = "英语", .name_en = "English", .tts_voice = "en_female_v1",
      .font_face = "noto_sc", .glossary_file = NULL },
    { .id = "ja", .name_zh = "日语", .name_en = "Japanese", .tts_voice = "ja_female_v1",
      .font_face = "noto_jp", .glossary_file = "glossary.ja.json" },
};
```

**约束**：`app_lang` 只管元数据与合法性判断，**不含任何提示词、不含音色实现**。
提示词与音色由中继侧 provider 负责——这样换模型不动固件。

## 3. 术语表（专业词必须走这条）

同传质量的差距，八成在专有名词上。术语表是级联方案相对端到端模型的**唯一独有优势**，必须做。

```jsonc
// docs/samples/glossary.sample.json（脱敏样例，真实表不进仓库）
{
  "version": 1,
  "domain": "machine-tool",
  "pairs": [
    { "src": "白班",   "en": "day shift",   "ja": "昼勤" },
    { "src": "节拍",   "en": "cycle time",  "ja": "タクトタイム" },
    { "src": "龙门",   "en": "gantry mill", "ja": "門形加工機" }
  ]
}
```

注入规则：

1. 每次只注入**命中的**条目，上限 20 条（贪心最长匹配，src 长度倒序）。
2. 注入位置在 MT 的 system prompt 尾部，格式固定为 `原文 => 译文`，不要解释性文字。
3. 命中率与注入条数必须写进 `METRICS` 日志，便于发现"术语表失效"。
4. 术语表按目标语言分开（`en` / `ja` 各自一列），不要一份表通吃。

## 4. 评测（每次涉及链路的 PR 必附）

### 4.1 语料要求

每个启用方向 **≥ 12 句**，构成固定：

| 类别 | 句数 | 例子 |
|---|---|---|
| 日常口语 | 5 | 「明天几点到厂里？」 |
| 设备/工艺专业 | 5 | 「这台龙门的主轴转速调到四千二」 |
| 长句（> 25 字 / 有从句） | 2 | 「因为昨天那批料硬度偏高，所以进给要放慢一点」 |

音频规格：16 kHz 单声道 s16le；安静环境；至少 2 个不同说话人（男/女各一）。
录音原件不进仓库（>5 MiB 且涉及隐私），只提交 `docs/metrics/` 下的结果表。

### 4.2 指标定义

| 指标 | 定义 | 目标 |
|---|---|---|
| **FTL** | 人声起点 → 首个译文字符上屏 | ≤ 1.2 s |
| **ETTFS** | 人声起点 → 喇叭首个音频块 | ≤ 1.5 s |
| **AL** | 平均落后：译文出字时间 − 对应原文发声时间，取均值 | ≤ 2.0 s |
| **TER** | 译文字错率（有参考译文时） | 记录不强求 |
| **主观分** | 5 分制：可懂、自然、术语正确 | ≥ 3.5 |

### 4.3 报告模板（贴进 PR）

```markdown
### 延迟实测 — 2026-11-28 — commit abc1234

环境：中继 = DGX GB10 / 中继版本 0.1.0 / Wi-Fi 5GHz RTT 4ms

| 方向 | FTL | ETTFS | AL | 备注 |
|---|---|---|---|---|
| zh→en | 0.98 s | 1.21 s | 1.6 s | 术语"节拍"命中 |
| en→zh | 1.05 s | 1.34 s | 1.8 s | — |
| zh→ja | 1.12 s | 1.42 s | 1.9 s | 日语「昼勤」读音正确 |
| ja→zh | 1.31 s | 1.66 s | 2.1 s | ⚠️ 超预算，原因：ja ASR 首字延迟 |

结论：ja→zh 未达标，下一步换 SenseVoice ja 模型或减小子块。
```

## 5. 加一个新语种（10 步，不许跳）

1. **确认 ASR 支持**：SenseVoice 覆盖？否则换模型或走 whisper。
2. **确认 TTS 支持**：CosyVoice 音色是否存在？日文汉字读音是否正常（见第 6 节）？
3. **确认字体**：该语言字形表是否已子集化并入包？`font_face` 是否指向正确族？
4. `app_lang` 注册表加一条（`id` / 显示名 / 音色 / 字体 / 术语表）。
5. 中继侧 `mt` provider 加该语言的 prompt 模板（正式/口语两档）。
6. 准备术语表（哪怕是空的，也要有文件，格式一致）。
7. 更新方向矩阵 + `app_lang_is_supported()`。
8. 录 12 句语料，跑第 4 节评测，结果落 `docs/metrics/`。
9. 更新 `ARCHITECTURE.md` 第 4 节方向表 + 本文件第 1 节。
10. 真机验证：屏上是否出现豆腐块？字形是否是该语言的正确写法？

## 6. 已知风险：日语

| 风险 | 表现 | 对策 |
|---|---|---|
| 汉字串味 | 日语汉字被按中文音读（CosyVoice 论文自述日文弱于韩文） | 实测挑音色；不行换 CosyVoice3 或专用 ja TTS |
| 字形错误 | 简中字形显示日文（`直`/`骨`/`步` 差异明显） | 日文文本强制 `noto_jp` 族 |
| 数字与单位读法 | 「1」读 `いち` 还是 `ひとつ`；「台」读 `だい` | 术语表加读法条目；TTS 侧数字规范化 |
| 敬语层级 | 商务场合用 `です・ます`，车间口语用 `だ・である` | MT prompt 增加语气档位，UI 提供"正式/口语"切换 |

## 7. 已知风险：中文→英文（专有名词）

- 厂内简称（"那台大机"、"二号线"）直译会失效 → 术语表兜底。
- 数字单位（"四千二"）需数字规范化，否则会译成 `four thousand two`。
- 人名/地名：v1 不做音译规则，靠 LLM；错了就进术语表。
