# -*- coding: utf-8 -*-
"""语言注册表：加一门语言只动这一个文件。

从 relay_pipeline.py 里拆出来的原因有两个：
1. 中继的 echo 模式要在没装 av/piper 的机器上也能跑，而 relay_pipeline 顶层
   import av。语言表和这些重依赖没关系，不该被拖累。
2. 加语言时要改的东西应该集中在一处。2026-11-30 之前语言散在五个地方
   （VOICES / LANG_NAME / ASR_PROMPT / Interpreter.PAIR / TtsEngine 的 if），
   加一门要改五遍，漏一处就是运行时怪现象。

每门语言需要准备的东西：ASR 语言码 + 领域提示词、MT 显示名、TTS 后端与音色，
以及（如果这门语言在设备屏上要显示）对应的字形。
"""

# ---------------------------------------------------------------- 语言注册表
#
# 加一门语言只该动这一张表，别处不该再出现 `if lang == "zh"` 这种分支——2026-11-30
# 之前语言是散在五处的（VOICES / LANG_NAME / ASR_PROMPT / Interpreter.PAIR /
# TtsEngine 里的 if），加一门要改五遍，改漏一处就是运行时怪现象。
#
# 字段说明：
#   asr      送给 whisper 的语言码。**粤语是 "zh" 不是 "yue"**，见下面 LANGS["yue"]
#   name     给 MT 看的语言名（MT_SYSTEM 里的 {src}/{dst}）
#   label    日志和屏显用的短名
#   prompt   ASR 领域提示词；空串=不挂。小模型才吃得出领域词的好处（zh 实测
#            CER 19.2% → 8.9%），但挂错了会把别的语言硬拽过来，所以按语言分开
#   tts      后端 + 音色。piper 只有中英音色，日语/粤语没有 → 只能 edge
#   yue_hint 只有粤语用：ASR 出来的普通话文本里出现这些字，说明原话是粤语
LANGS = {
    "zh": {
        "asr": "zh",
        "name": "Simplified Chinese",
        "label": "中文",
        "tts": ("edge", "zh-CN-XiaoxiaoNeural"),
        "prompt": (
            "车间里的机床有龙门铣、铣床、车床、磨床、钻床和加工中心。"
            "主轴转速、进给量、切削参数按工艺卡设定。"
            "刀片磨损了就换刀，夹具和卡盘要先找正。"
            "螺纹孔、螺栓、螺母和垫片的尺寸看图纸公差，差几丝就得返工。"
            "加工完送到质检，检验合格再入库发货。"
            "这批件的图号件号写在工艺卡上，交期是下周五，客户下午来验货。"
        ),
    },
    "en": {
        "asr": "en",
        "name": "English",
        "label": "English",
        "tts": ("piper", "en_US-lessac-medium"),
        # 英文方向必须留空：挂中文提示词会把英文硬拽成中文（ERP 那台踩过）
        "prompt": "",
    },
    "ja": {
        "asr": "ja",
        "name": "Japanese",
        "label": "日本語",
        "tts": ("edge", "ja-JP-NanamiNeural"),
        # 2026-11-30 实测：不挂提示词时「公差」会听成「考察」、「納期」听成「おき」，
        # 所以日语必须有自己的一份，不能借中文的（中日同形词太多，借了更乱）。
        "prompt": (
            "工場の機械には、門形フライス盤、フライス盤、旋盤、研削盤、ボール盤、"
            "マシニングセンタがあります。"
            "主軸回転数、送り量、切削条件は工程表どおりに設定します。"
            "刃具が摩耗したら交換して、治具とチャックは芯出ししてから使います。"
            "タップ穴、ボルト、ナット、ワッシャーの寸法は図面の公差を見て、"
            "少しでも外れたら加工し直しです。"
            "加工が終わったら検査に回して、合格してから出荷します。"
            "このワークの図面番号と部品番号は工程表に書いてあります。"
            "納期は来週の金曜日で、客先は午後に検品に来ます。"
        ),
    },
    "yue": {
        # 粤语**必须按 zh 转写**。同一段粤语音频实测：
        #   language="yue" -> 12645 ms，输出 'This is.'（等于不支持）
        #   language="zh"  ->  1443 ms，输出 '这个图纸的公差要确认一下,交期是下个礼拜五。'
        # whisper 顺手就把粤语写成了普通话书面语——"粤语说、普通话播"要的正是这个。
        "asr": "zh",
        # 目标方向要的是**口语粤语、简体字**：简体是为了设备字库能小一半，
        # 口语是为了 zh-HK 音色读起来自然（书面语会被读成新闻联播腔）。
        "name": "colloquial Cantonese written in Simplified Chinese characters",
        "label": "粵語",
        "tts": ("edge", "zh-HK-HiuMaanNeural"),
        "prompt": "",  # 复用 zh 的提示词（ASR 那边语言码也是 zh）
        "yue_hint": tuple("嘅咗唔冇喺哋乜嘢睇揾嗰啲佢咁噉嚟攞瞓"),
    },
}

# 粤语没有独立提示词，借用中文那份（ASR 语言码一样），但要在取用时明确指到 zh
for _k in ("yue",):
    LANGS[_k]["prompt_source"] = "zh"

# 兼容旧名字：评测脚本和 asr_server 的提示词都还按 {lang: prompt} 取
LANG_NAME = {k: v["name"] for k, v in LANGS.items()}
ASR_PROMPT = {k: (LANGS[v.get("prompt_source", k)]["prompt"]) for k, v in LANGS.items()}
VOICES = {k: v["tts"][1] for k, v in LANGS.items() if v["tts"][0] == "piper"}

# 支持的语言对。设备 UI 靠这份列表做菜单，所以顺序就是菜单顺序。
PAIRS = [
    {"id": "zh:en", "label": "中 ⇄ 英"},
    {"id": "zh:ja", "label": "中 ⇄ 日"},
    {"id": "zh:yue", "label": "普 ⇄ 粤"},
]
DEFAULT_PAIR = "zh:en"


def parse_pair(text):
    """'zh:ja' -> ('zh','ja')。顺序有意义：第一个是"我方"，第二个是"对方"。"""
    parts = [p.strip() for p in str(text).replace("/", ":").replace("-", ":").split(":") if p.strip()]
    if len(parts) != 2:
        raise ValueError(f"bad pair {text!r}, expect 'zh:ja'")
    a, b = parts
    for code in (a, b):
        if code not in LANGS:
            raise ValueError(f"unknown language {code!r}; known: {', '.join(LANGS)}")
    if a == b:
        raise ValueError("pair must be two different languages")
    return a, b
