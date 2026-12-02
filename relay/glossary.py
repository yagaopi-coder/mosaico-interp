# -*- coding: utf-8 -*-
"""术语表：让「盖套」译成 cover sleeve 而不是 cover sheet。

为什么要单独一个文件：
1. relay_pipeline.py 顶层 import av，而术语匹配只是字符串活，不该被重依赖拖累
   （和 2026-11-30 拆 langs.py 是同一个理由）；
2. 术语表要能被单测、被管理接口写、被 heat-reload，混在流水线里没法测。

三件事，别混：
   · LANGS[lang]["prompt"]  —— **ASR 领域词表**，让 whisper 别把「螺纹孔」听成同音字。
                                它属于识别阶段，本模块不碰。
   · TERM_FIX（termfix.py）  —— **ASR 事后同音字硬纠**，错的写法在车间语境里没有歧义，
                                所以敢盲替。本模块也不碰（它认的是错字，不是术语）。
   · 本模块 glossary        —— **翻译阶段的术语约束**：命中了就把「X 必须译成 Y」
                                塞进 MT 的 system 提示。改的是译文，不改原文。

设计取舍（都踩过或有明确理由）：
  · **只对命中的术语注入**，不是把整张表塞进提示词。200 条全塞会挤占 prompt 预算、
    拖慢首 token，而且模型对远处指令的服从度会掉。
  · **每段最多注入 MAX_INJECT 条**。超过就按「术语在句中出现的位置」取靠前的，
    因为同传是短句，靠前的往往才是这句的主语。
  · 拉丁语系用词边界匹配。中文没有词边界，只能子串匹配——所以中文术语要写完整词
    （写「盖」会把「覆盖」也命中）。
  · 加载失败/文件坏了**不能把中继搞挂**：退化成"没有术语表"，打一行日志。
"""

from __future__ import annotations

import json
import os
import re
import threading

# 术语表文件位置。默认跟本文件放一起；想放到 ~/.mosaico 之类就设 MOSAICO_GLOSSARY。
DEFAULT_PATH = os.environ.get("MOSAICO_GLOSSARY", "").strip() or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "glossary.json")

# 硬上限。超过就截断而不是报错——中继是线上服务，宁可少注入几条也不能拒绝服务。
MAX_TERMS = 200
MAX_INJECT = 8

# 拉丁语系要按词边界匹配，否则 "cover" 会命中 "discover"。
_LATIN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 .,'/&+-]*$")


def _is_latin(term: str) -> bool:
    return bool(_LATIN.match(term.strip()))


def _contains(text: str, term: str) -> bool:
    """术语是否出现在文本里。拉丁按词边界（大小写不敏感），其余按子串。"""
    if not term:
        return False
    if _is_latin(term):
        pat = r"(?<![A-Za-z0-9])" + re.escape(term) + r"(?![A-Za-z0-9])"
        return re.search(pat, text, re.IGNORECASE) is not None
    return term in text


class Glossary:
    """一张多语言术语表 + 命中注入。线程安全（热加载用一把锁）。"""

    def __init__(self, path: str | None = None):
        self.path = path or DEFAULT_PATH
        self._lock = threading.Lock()
        self._terms: list[dict] = []      # [{"zh":..., "en":..., "ja":..., "aliases":[...]}]
        self._mtime: float | None = None   # None = 还没读过
        self.error = ""                    # 非空表示上次加载失败
        self.hits = 0                      # 命中段数（给管理面看效果）
        self.matched = 0                   # 累计命中条数（≤ MAX_INJECT/段）
        self.injected = 0                  # 累计真正写进提示词的条数

    # ------------------------------------------------------------ 加载
    def _load(self, force: bool = False) -> None:
        try:
            mtime = os.path.getmtime(self.path)
        except OSError:
            # 文件不存在是合法状态（没配术语表），不是错误。
            self._terms, self._mtime, self.error = [], None, ""
            return
        if not force and self._mtime == mtime:
            return

        try:
            with open(self.path, encoding="utf-8") as fp:
                data = json.load(fp)
            terms = data.get("terms") if isinstance(data, dict) else data
            if not isinstance(terms, list):
                raise ValueError("terms 必须是数组")
            clean, seen = [], set()
            for row in terms:
                if not isinstance(row, dict):
                    continue
                # 只保留有内容的字符串字段；aliases 是 dict，必须单独放行，
                # 否则会被这条过滤掉——2026-12-02 就是这么让别名静默失效的。
                item = {k: v.strip() for k, v in row.items()
                        if isinstance(v, str) and v.strip()}
                ali = row.get("aliases")
                if isinstance(ali, dict) or isinstance(ali, list):
                    item["aliases"] = ali
                if len(item) < 2:         # 至少两个语言才算术语行
                    continue
                # 去重只比语言列，不比 aliases（dict 不可哈希，且别名不同不算重复行）
                key = tuple(sorted((k, v) for k, v in item.items() if k != "aliases"))
                if key in seen:
                    continue
                seen.add(key)
                clean.append(item)
                if len(clean) >= MAX_TERMS:
                    break
            self._terms = clean
            self._mtime = mtime
            self.error = ""
        except Exception as exc:          # 坏文件不能拖垮中继
            self.error = f"{type(exc).__name__}: {exc}"
            # 记下 mtime：否则每段翻译都会重解析一次坏文件、每段刷一行日志。
            # 用户改好文件 mtime 就变了，会自动重试。
            self._mtime = mtime
            # 保留上一份能用的表，不要清空——线上正在跑，别因为一次手抖丢术语。
            print(f"glossary: reload failed ({self.error}); keeping "
                  f"{len(self._terms)} previous terms", flush=True)

    def reload(self) -> None:
        with self._lock:
            self._load(force=True)

    def terms(self) -> list[dict]:
        with self._lock:
            self._load()
            return list(self._terms)

    def status(self) -> dict:
        with self._lock:
            self._load()
            return {"path": self.path, "terms": len(self._terms),
                    "hits": self.hits, "matched": self.matched,
                    "injected": self.injected,
                    "error": self.error, "max_inject": MAX_INJECT}

    # ------------------------------------------------------------ 匹配
    def match(self, text: str, src: str, dst: str) -> list[tuple[str, str]]:
        """返回 [(源术语, 目标术语)]，按在句中出现的位置排序，最多 MAX_INJECT 条。

        🔴 **别名只参与匹配，不改原文**（2026-12-02 老板定的口径）：
        车间说「机加工」，规范词是「切削加工」，译文走 machining——但**字幕仍然是「机加工」**。
        改写原文会让用户看到一句自己没说过的话，这是产品禁忌，不是技术取舍。

        只取两边都有值的行：有 zh/en 没有 ja 的行，在中→日方向会被跳过——
        宁可让模型自由发挥，也不要给它一个残缺的映射。
        """
        if not text or not src or not dst or src == dst:
            return []
        with self._lock:
            self._load()
            rows = list(self._terms)

        found: list[tuple[int, str, str]] = []
        for row in rows:
            d = row.get(dst, "")
            if not d:
                continue
            # 每一行最多出一条：规范词和它的口头说法同时出现时，取句中最靠前的那个
            # 作为"锚点"（提示词里写用户实际说过的那个说法，模型最容易对上）。
            anchor = None
            for cand in _candidates(row, src):
                pos = _first_pos(text, cand)
                if pos >= 0 and (anchor is None or pos < anchor[0]):
                    anchor = (pos, cand)
            if anchor:
                found.append((anchor[0], anchor[1], d))

        if not found:
            return []

        # 🔴 去掉重叠的短词：命中「螺纹孔」时不要再注入「螺纹」，
        # 命中 "interference fit" 时不要再注入 "fit" ——否则提示词会自相矛盾
        # （"interference fit → 过盈配合" 和 "fit → 配合" 同时出现），
        # 而且白占 MAX_INJECT 的配额。同位置时长词优先。
        found.sort(key=lambda x: (x[0], -len(x[1])))
        kept: list[tuple[int, str, str]] = []
        spans: list[tuple[int, int]] = []
        for pos, s, d in found:
            end = pos + len(s)
            if any(not (end <= ks or pos >= ke) for ks, ke in spans):
                continue
            kept.append((pos, s, d))
            spans.append((pos, end))

        picked = kept[:MAX_INJECT]
        self.hits += 1
        self.matched += len(picked)
        return [(s, d) for _, s, d in picked]


    def mt_instruction(self, text: str, src: str, dst: str) -> str:
        """拼到 MT system 尾部的术语约束。没有命中就返回空串（调用方据此跳过）。"""
        pairs = self.match(text, src, dst)
        if not pairs:
            return ""
        self.injected += len(pairs)
        lines = "\n".join(f"- {s} → {d}" for s, d in pairs)
        return ("\n\nGlossary — these terms MUST be translated exactly as given, "
                "even if a different wording would read more naturally:\n" + lines)

    # ------------------------------------------------------------ 别名
    def canonical(self, text: str, lang: str) -> tuple[str, list[tuple[str, str]]]:
        """把口头说法改写成规范词。

        🔴 **流水线不调它**（2026-12-02）：改写原文会让字幕变成用户没说过的话。
        别名现在由 ``match()`` 直接参与匹配，同样能约束译文，但不碰字幕。
        保留这个方法是为了管理面/评测脚本需要"规范化后的原文"时用。
        """
        if not text:
            return text, []
        with self._lock:
            self._load()
            rows = list(self._terms)

        applied: list[tuple[str, str]] = []
        for row in rows:
            good = row.get(lang, "")
            if not good:
                continue
            for alias in sorted(_aliases(row, lang), key=len, reverse=True):
                if alias and alias != good and alias in text:
                    text = text.replace(alias, good)
                    applied.append((alias, good))
        return text, applied


def _candidates(row: dict, lang: str) -> list[str]:
    """某个语言下这一行的所有写法：规范词 + 别名（规范词在前，同位置时优先用它）。"""
    out: list[str] = []
    good = row.get(lang, "")
    if good:
        out.append(good)
    out.extend(x for x in _aliases(row, lang) if x and x != good)
    return out


def _aliases(row: dict, lang: str) -> list[str]:
    """取某个语言的别名列表：row["aliases"]["zh"] 或 row["aliases_zh"]。"""
    out: list[str] = []
    ali = row.get("aliases")
    if isinstance(ali, dict):
        v = ali.get(lang)
        if isinstance(v, str):
            out.append(v)
        elif isinstance(v, list):
            out.extend(x for x in v if isinstance(x, str))
    return out


def _first_pos(text: str, term: str) -> int:
    """术语在文本里第一次出现的位置，没有返回 -1。

    🔴 拉丁语系必须按词边界（否则 "cover" 命中 "discover"）；
    **中文不能按边界**——中文术语常常紧贴数字，如「M6螺纹孔」「Ra3.2表面粗糙度」，
    用了 ``(?<![A-Za-z0-9])`` 会因为前面是 '6'/'2' 而漏掉。所以按语言分开处理。
    """
    if not term:
        return -1
    if _is_latin(term):
        m = re.search(r"(?<![A-Za-z0-9])" + re.escape(term) + r"(?![A-Za-z0-9])",
                      text, re.IGNORECASE)
        return m.start() if m else -1
    return text.find(term)



# 进程级单例：流水线直接用 GLOSSARY，不用每次构造。
GLOSSARY = Glossary()
