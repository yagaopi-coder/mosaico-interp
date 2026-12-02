# -*- coding: utf-8 -*-
"""TERM_FIX 单测：不依赖 av/piper/key，纯字符串逻辑，随时可跑。

    python3 relay/test_termfix.py

这张表是"改了原文就等于改了字幕"的硬替换，写错一条就是把用户没说过的话
显示在屏幕上。所以这里的测试重点不是"能纠错"，而是**别把对的改错**。
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import termfix as T  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))


class TestTableShape(unittest.TestCase):
    """表本身的结构约束。"""

    def test_not_empty(self):
        self.assertGreaterEqual(len(T.TERM_FIX), 20, "表太小，是不是被截断了？")

    def test_pairs_are_two_nonempty_strings(self):
        for row in T.TERM_FIX:
            self.assertIsInstance(row, tuple)
            self.assertEqual(len(row), 2, f"不是二元组: {row!r}")
            bad, good = row
            self.assertTrue(bad, f"空错字: {row!r}")
            self.assertTrue(good, f"空正字: {row!r}")
            self.assertTrue(bad.strip() == bad and good.strip() == good,
                            f"前后带空白会被 in 判错: {row!r}")

    def test_no_identity_mapping(self):
        """错字与正字相同 = 这条什么都不做，纯占位，一定是手误。"""
        for bad, good in T.TERM_FIX:
            self.assertNotEqual(bad, good, f"错字和正字一样: {bad}")

    def test_no_duplicate_bad(self):
        """同一个错字写两遍、却映射到不同正字 = 结果取决于顺序，必须消掉。"""
        seen = {}
        for bad, good in T.TERM_FIX:
            if bad in seen:
                self.assertEqual(
                    seen[bad], good,
                    f"「{bad}」同时映射到「{seen[bad]}」和「{good}」，后者永远不生效")
            seen[bad] = good

    def test_positive_longer_than_negative(self):
        """正字一般不会比错字短；短了说明可能把"删字"当成了纠错。"""
        for bad, good in T.TERM_FIX:
            self.assertGreaterEqual(len(good), len(bad) - 1,
                                    f"「{bad}」→「{good}」长度可疑")


class TestFixBehaviour(unittest.TestCase):
    def test_empty_and_none(self):
        self.assertEqual(T.fix_terms(""), "")
        self.assertIsNone(T.fix_terms(None))

    def test_clean_text_untouched(self):
        """已经是对的原文，一个字都不能动——这是最要紧的一条。"""
        for text in ("这批件的图号写在工艺卡上。",
                     "光洁度不够，得再磨一遍。",
                     "主轴转速提高到一千二。",
                     "龙门铣今天停机保养。"):
            self.assertEqual(T.fix_terms(text), text)

    def test_confirmed_audit_entries(self):
        """2026-12-02 审计实听错的 8 条，逐条钉住（回归用）。"""
        cases = {
            "直转快焊歪了": "止转块焊歪了",
            "剑槽宽了两个丝": "键槽宽了两个丝",
            "削孔铰一下就能装": "销孔铰一下就能装",
            "这个孔要绞孔": "这个孔要铰孔",
            "唐孔留20丝余料": "镗孔留20丝余量",
            "这批件要吊制处理": "这批件要调质处理",
            "原跳动超了半个丝": "圆跳动超了半个丝",
            "拿色规试一下": "拿塞规试一下",
            # 本次问题的起点：句首短短语里「紧配」被听成「锦配」。
            "锦配不行，光洁度不够": "紧配不行，光洁度不够",
        }
        for bad_text, want in cases.items():
            self.assertEqual(T.fix_terms(bad_text), want, f"输入 {bad_text!r}")

    def test_context_only_entry_does_not_eat_legal_word(self):
        """「余料」是合法词，只有跟着「丝」时才替成「余量」。"""
        self.assertEqual(T.fix_terms("剩下的余料退回仓库"), "剩下的余料退回仓库")
        self.assertEqual(T.fix_terms("留二十丝余料"), "留二十丝余量")

    def test_idempotent(self):
        """替一次和替两次结果必须相同，否则流水线重跑会漂。"""
        text = "剑槽宽了两个丝，唐孔留20丝余料。"
        once = T.fix_terms(text)
        self.assertEqual(T.fix_terms(once), once)


class TestAgainstGlossary(unittest.TestCase):
    """纠错表里的正字，应该是术语表/词表里真实存在的词，不是拍脑袋写的。"""

    def setUp(self):
        import json

        self.prompt = ""
        p = os.path.join(HERE, "langs.py")
        if os.path.exists(p):
            import langs

            self.prompt = langs.LANGS["zh"]["prompt"]

        self.gloss = []
        gp = os.path.join(HERE, "glossary.json")
        if os.path.exists(gp):
            with open(gp, encoding="utf-8") as fp:
                data = json.load(fp)
            rows = data.get("terms") if isinstance(data, dict) else data
            for row in rows:
                if isinstance(row, dict) and isinstance(row.get("zh"), str):
                    self.gloss.append(row["zh"].strip())

    def test_positive_forms_exist_somewhere(self):
        """每个正字要么在 zh 词表里，要么在术语表里。

        审计实听错的那批术语本来就是为它们才加进词表的，所以这条能同时
        抓出"术语表加了、纠错表抄错字"这种不一致。
        """
        # 两个例外，各有明确理由，不是漏网：
        #   外协单 —— zh 词表里只有口语形式的「外协」。纠错照样生效：外鞋单/外斜单/
        #             外协担 都错在头两个字，跟「单」在不在词表里无关。
        #   丝余量 —— 它不是一个独立术语，是 ("丝余料","丝余量") 这条**上下文**纠错
        #             的右半边，单独拿出来放进词表反而会让 whisper 多背一个怪词。
        not_in_vocab = {"外协单", "丝余量"}

        known = set(self.gloss)
        known.update(x.strip() for x in self.prompt.split(",") if x.strip())
        self.assertTrue(known, "既没读到 langs.py 也没读到 glossary.json")
        missing = [g for _, g in T.TERM_FIX
                   if g not in known and g not in not_in_vocab]
        self.assertFalse(missing, f"这些正字在词表/术语表里找不到: {missing}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
