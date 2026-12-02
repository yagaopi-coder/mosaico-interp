# -*- coding: utf-8 -*-
"""术语表单测：不依赖 av/piper/key，纯字符串逻辑，随时可跑。

    python3 relay/test_glossary.py
"""

import json
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import glossary as G  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))


class TestLoad(unittest.TestCase):
    def test_default_file_loads(self):
        gl = G.Glossary(os.path.join(HERE, "glossary.json"))
        terms = gl.terms()
        self.assertGreaterEqual(len(terms), 20, "术语表条目太少，是不是没读到？")
        self.assertEqual(gl.error, "")

    def test_missing_file_is_ok(self):
        gl = G.Glossary(os.path.join(HERE, "__nope__.json"))
        self.assertEqual(gl.terms(), [])
        self.assertEqual(gl.error, "")

    def test_broken_file_keeps_previous(self):
        d = tempfile.mkdtemp()
        p = os.path.join(d, "g.json")
        with open(p, "w", encoding="utf-8") as fp:
            json.dump({"terms": [{"zh": "盖套", "en": "cover sleeve"}]}, fp)
        gl = G.Glossary(p)
        self.assertEqual(len(gl.terms()), 1)

        with open(p, "w", encoding="utf-8") as fp:
            fp.write("{ 这不是 json")
        time.sleep(0.01)
        os.utime(p, (time.time() + 5, time.time() + 5))
        gl.reload()
        self.assertNotEqual(gl.error, "", "坏文件必须报错")
        self.assertEqual(len(gl.terms()), 1, "坏文件不能把旧表清空——线上还在跑")


class TestMatch(unittest.TestCase):
    def setUp(self):
        self.gl = G.Glossary(os.path.join(HERE, "glossary.json"))

    def test_zh_to_en(self):
        pairs = self.gl.match("这个盖套的公差超差了", "zh", "en")
        got = dict(pairs)
        self.assertEqual(got.get("盖套"), "cover sleeve")
        self.assertEqual(got.get("公差"), "tolerance")
        self.assertEqual(got.get("超差"), "out of tolerance")

    def test_ordered_by_position(self):
        pairs = self.gl.match("公差没问题，盖套要返工", "zh", "en")
        self.assertEqual([s for s, _ in pairs], ["公差", "盖套", "返工"],
                         "必须按句中出现顺序，前面的才是主语")

    def test_zh_to_ja(self):
        pairs = dict(self.gl.match("螺纹孔的倒角太小", "zh", "ja"))
        self.assertEqual(pairs.get("螺纹孔"), "ねじ穴")
        self.assertEqual(pairs.get("倒角"), "面取り")

    def test_no_hit_returns_empty(self):
        self.assertEqual(self.gl.match("今天天气不错", "zh", "en"), [])
        self.assertEqual(self.gl.mt_instruction("今天天气不错", "zh", "en"), "")

    def test_latin_word_boundary(self):
        """cover sleeve 不能命中 discover sleeve —— 拉丁语系必须按词边界。"""
        self.assertEqual(self.gl.match("discover sleeve", "en", "zh"), [])
        pairs = self.gl.match("replace the cover sleeve", "en", "zh")
        self.assertEqual(dict(pairs).get("cover sleeve"), "盖套")

    def test_latin_case_insensitive(self):
        self.assertTrue(self.gl.match("COVER SLEEVE", "en", "zh"))

    def test_missing_target_language_is_skipped(self):
        """只有 zh/en 没有 ja 的行，在 zh→ja 方向要跳过，不给残缺映射。"""
        d = tempfile.mkdtemp()
        p = os.path.join(d, "g.json")
        with open(p, "w", encoding="utf-8") as fp:
            json.dump({"terms": [{"zh": "试件", "en": "test piece"}]}, fp)
        gl = G.Glossary(p)
        self.assertEqual(dict(gl.match("试件到了", "zh", "en")).get("试件"), "test piece")
        self.assertEqual(gl.match("试件到了", "zh", "ja"), [])

    def test_max_inject(self):
        d = tempfile.mkdtemp()
        p = os.path.join(d, "g.json")
        rows = [{"zh": f"词{i}", "en": f"word{i}"} for i in range(20)]
        with open(p, "w", encoding="utf-8") as fp:
            json.dump({"terms": rows}, fp)
        gl = G.Glossary(p)
        text = "".join(f"词{i}" for i in range(20))
        self.assertEqual(len(gl.match(text, "zh", "en")), G.MAX_INJECT)

    def test_same_language_is_noop(self):
        self.assertEqual(self.gl.match("盖套", "zh", "zh"), [])

    def test_instruction_format(self):
        ins = self.gl.mt_instruction("盖套的公差", "zh", "en")
        self.assertIn("Glossary", ins)
        self.assertIn("盖套 → cover sleeve", ins)
        self.assertIn("公差 → tolerance", ins)


class TestAliases(unittest.TestCase):
    def test_canonical(self):
        d = tempfile.mkdtemp()
        p = os.path.join(d, "g.json")
        with open(p, "w", encoding="utf-8") as fp:
            json.dump({"terms": [{"zh": "盖套", "en": "cover sleeve",
                                  "aliases": {"zh": ["盖套子"]}}]}, fp)
        gl = G.Glossary(p)
        text, applied = gl.canonical("这个盖套子要换", "zh")
        self.assertEqual(text, "这个盖套要换")
        self.assertEqual(applied, [("盖套子", "盖套")])
        # 纠正之后必须能命中 MT 约束，否则这一步白做
        self.assertEqual(dict(gl.match(text, "zh", "en")).get("盖套"), "cover sleeve")

    def test_no_alias_no_change(self):
        gl = G.Glossary(os.path.join(HERE, "glossary.json"))
        text, applied = gl.canonical("这个盖套要换", "zh")
        self.assertEqual(text, "这个盖套要换")
        self.assertEqual(applied, [])


class TestHotReload(unittest.TestCase):
    def test_mtime_reload(self):
        d = tempfile.mkdtemp()
        p = os.path.join(d, "g.json")
        with open(p, "w", encoding="utf-8") as fp:
            json.dump({"terms": [{"zh": "甲", "en": "alpha"}]}, fp)
        gl = G.Glossary(p)
        self.assertEqual(dict(gl.match("甲", "zh", "en")), {"甲": "alpha"})

        with open(p, "w", encoding="utf-8") as fp:
            json.dump({"terms": [{"zh": "乙", "en": "beta"}]}, fp)
        os.utime(p, (time.time() + 5, time.time() + 5))
        # 不调 reload()，靠 match 里的自动加载
        self.assertEqual(dict(gl.match("乙", "zh", "en")), {"乙": "beta"})
        self.assertEqual(gl.match("甲", "zh", "en"), [])

    def test_status(self):
        gl = G.Glossary(os.path.join(HERE, "glossary.json"))
        gl.match("盖套", "zh", "en")
        st = gl.status()
        self.assertGreater(st["terms"], 0)
        self.assertEqual(st["hits"], 1)
        self.assertGreaterEqual(st["matched"], 1)
        # injected 只统计真正写进提示词的，match 不算
        self.assertEqual(st["injected"], 0)
        gl.mt_instruction("盖套", "zh", "en")
        self.assertGreaterEqual(gl.status()["injected"], 1)


class TestPipelineIntegration(unittest.TestCase):
    """把提示词真的接进 MT 请求体里验证一遍（不联网：拦 urlopen）。"""

    def _translate(self, text, src, dst, hint):
        try:
            import relay_pipeline as rp
        except Exception as exc:          # 缺 av 也能跑到这里
            self.skipTest(f"relay_pipeline 不可导入：{exc}")
        captured = {}

        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps(
                    {"choices": [{"message": {"content": "  cover sleeve  "}}]}
                ).encode()

        def fake_urlopen(req, timeout=60):
            captured["body"] = json.loads(req.data.decode())
            return FakeResp()

        orig = rp.urllib.request.urlopen
        rp.urllib.request.urlopen = fake_urlopen
        try:
            tr = rp.Translator(url="http://127.0.0.1:9/v1/chat/completions",
                               model="dummy", key="dummy")
            out = tr.translate(text, src, dst, glossary_hint=hint)
        finally:
            rp.urllib.request.urlopen = orig
        return captured["body"], out

    def test_hint_appended_to_system(self):
        body, out = self._translate("这个盖套的公差", "zh", "en",
                                    "\n\nGlossary:\n- 盖套 → cover sleeve")
        system = body["messages"][0]["content"]
        self.assertTrue(system.startswith("You are a professional simultaneous interpreter"))
        self.assertTrue(system.rstrip().endswith("- 盖套 → cover sleeve"),
                        "术语约束必须在 system 尾部")
        self.assertEqual(body["messages"][1]["content"], "这个盖套的公差")
        self.assertEqual(out["text"], "cover sleeve", "首尾空白/引号必须被清掉")

    def test_no_hint_is_byte_identical_to_before(self):
        """没命中术语时，请求体必须与改造前完全一致——99% 的段都走这条路。"""
        import relay_pipeline as rp
        body, _ = self._translate("今天天气不错", "zh", "en", "")
        expect = rp.MT_SYSTEM.format(src="Simplified Chinese", dst="English")
        self.assertEqual(body["messages"][0]["content"], expect)


class TestColloquialAliases(unittest.TestCase):
    """2026-12-02 老板定的口径：以通用机械术语为准，口头说法只当匹配锚点，不改字幕。"""

    def setUp(self):
        self.gl = G.Glossary(os.path.join(HERE, "glossary.json"))

    def test_colloquial_hits_standard_term(self):
        """「机加工」按「切削加工 → machining」约束，但原文不被改写。"""
        pairs = self.gl.match("机加工要多少钱", "zh", "en")
        self.assertEqual(dict(pairs).get("机加工"), "machining",
                         "口头说法要挂在规范词的译文上，锚点用用户实际说的那个说法")

    def test_formal_term_also_hits(self):
        pairs = dict(self.gl.match("切削加工的精度", "zh", "en"))
        self.assertEqual(pairs.get("切削加工"), "machining")

    def test_one_pair_per_row(self):
        """规范词和口头说法同时出现，只出一条，别把 8 条配额浪费在同一行上。"""
        pairs = self.gl.match("机加工和切削加工是一回事", "zh", "en")
        self.assertEqual(sum(1 for _, d in pairs if d == "machining"), 1)

    def test_roughness_alias(self):
        pairs = dict(self.gl.match("这块板的光洁度不够", "zh", "en"))
        self.assertEqual(pairs.get("光洁度"), "surface roughness")

    def test_fit_aliases(self):
        pairs = dict(self.gl.match("这里要紧配", "zh", "en"))
        self.assertEqual(pairs.get("紧配"), "interference fit")

    def test_chinese_term_touching_digits(self):
        """M6螺纹孔：中文术语紧贴数字也必须命中（中文不能按词边界匹配）。"""
        pairs = dict(self.gl.match("攻 M6螺纹孔四个", "zh", "en"))
        self.assertEqual(pairs.get("螺纹孔"), "threaded hole")

    def test_no_substring_false_positive(self):
        """别名「刀」已删除，不能因为句中出现「刀片」就注入 cutting tool。"""
        pairs = dict(self.gl.match("买刀片", "zh", "en"))
        self.assertEqual(pairs.get("刀片"), "insert")
        self.assertNotIn("刀", pairs)

    def test_adjacent_overlap_keeps_earlier(self):
        """「换刀片」同时命中「换刀」和「刀片」，两者重叠——只留靠前的那个。

        这不是完美解：中文没有词边界，"换刀片"更贴切的术语其实是「刀片」。
        但注入「换刀 → tool change」也不会把意思带错（换刀片本来就是换刀），
        而多加一条正则词分割不值得。**别再"优化"这个规则**，收益小于风险。
        """
        pairs = self.gl.match("换刀片", "zh", "en")
        self.assertEqual(len(pairs), 1)
        self.assertIn(pairs[0][0], ("换刀", "刀片"))

    def test_overlapping_shorter_term_dropped(self):
        """命中「螺纹孔」就不要再注入「螺纹」——重叠会自相矛盾且白占配额。"""
        pairs = self.gl.match("M6螺纹孔攻丝", "zh", "en")
        self.assertEqual(dict(pairs).get("螺纹孔"), "threaded hole")
        self.assertNotIn("螺纹", dict(pairs))

    def test_overlapping_latin_dropped(self):
        """interference fit 命中时，不要再注入 fit。"""
        pairs = self.gl.match("check the interference fit", "en", "zh")
        got = dict(pairs)
        self.assertEqual(got.get("interference fit"), "过盈配合")
        self.assertNotIn("fit", got)


class TestAsrPromptCoversAliases(unittest.TestCase):
    """ASR 词表要覆盖「口头说法」，否则术语表根本没机会生效。

    2026-12-02 实测教训：原话「**紧**配不行」被 ASR 听成「**锦**配不行」，
    glossary 匹配不到 → 译成 "The fit won't work"。
    **术语表只管 MT，救不了 ASR 听错**，所以这里的守卫是必要的。
    """

    def setUp(self):
        import langs
        self.prompt = langs.LANGS["zh"]["prompt"]

    def test_spoken_forms_present(self):
        for term in ("紧配", "光洁度", "盖套", "止转块"):
            self.assertIn(term, self.prompt, f"ASR 词表缺「{term}」，会被听错")

    def test_prompt_stays_short(self):
        """whisper initial_prompt 只吃 224 token，太长会静默截断。"""
        terms = [t.strip() for t in self.prompt.split(",") if t.strip()]
        self.assertLessEqual(len(terms), 70, f"词表 {len(terms)} 个，已超预算（<=70）")
        self.assertLessEqual(len(self.prompt), 700, f"词表 {len(self.prompt)} 字，已超预算（<=700）")

    def test_prompt_is_term_list_not_sentence(self):
        """必须是逗号分隔的词表：连贯句子会在没人声的段上被原样背出来。"""
        self.assertNotIn("。", self.prompt)
        self.assertNotIn("，", self.prompt)


if __name__ == "__main__":
    unittest.main(verbosity=2)
