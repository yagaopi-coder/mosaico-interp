#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成设备端显示字体 components/app_ui/ui/fonts/MosaicoSans.subset.ttf 与配套字符集 mosaico_charset.txt。

这是构建期工具，不是运行时依赖。改语言/改字库时才需要跑一次，产物要提交进仓库。

── 为什么要三颗字体合并 ──────────────────────────────────────────────
GSP 的每个控件只有一个 `font` 属性，类型就是单个路径，没有 fallback 列表
（见 esp-gsp docs/en/components/label.md 的属性表）。而字幕的「译文」这一行随
语言对切换要显示：汉字（外译中）、韩文（中译韩）、带音标的拉丁字母（法/西/波的原文行）。
一块屏上就一个文本控件，只能由同一颗字体承担。

三个来源，缺一不可：
  1. NotoSansSC-Regular.subset.ttf   现有屏上字体（7647 汉字 + 191 假名 + ASCII）
     沿用它而不是从可变字体重建，是为了屏上中文的字形与度量一个像素都不变。
  2. NotoSansKR-Regular              取 KS X 1001 的 2350 个韩文音节
  3. NotoSans-Regular                取 U+00A1–U+017F + 常用标点
     为什么不直接用源 1、2 里现成的拉丁：Noto Sans SC 与 Noto Sans KR 的
     拉丁扩展 A 区都只收了一半，恰好缺波兰文的 ĄąĆćĘęŁłŚśŹźŻż（实测 98 个字符
     查不到字形）。Noto Sans 是它们拉丁部分的同一套设计，合进来风格连续。

── 源字体从哪来 ───────────────────────────────────────────────────
Google Fonts CSS API 给的是完整 TTF（不带 UA 的请求会拿到 ttf 而不是 woff2）：
    curl -s 'https://fonts.googleapis.com/css2?family=Noto+Sans+KR:wght@400' | grep -o 'https://fonts.gstatic.com[^)]*'
    curl -s 'https://fonts.googleapis.com/css2?family=Noto+Sans:wght@400'    | grep -o 'https://fonts.gstatic.com[^)]*'
两者都是 SIL OFL 1.1，可再分发；合并后的字体沿用 OFL，改了名（不用 Reserve Font Name）。

── 用法 ───────────────────────────────────────────────────────────
    python build_font.py --kr /path/NotoSansKR-Regular.ttf --latin /path/NotoSans-Regular.ttf
默认从本脚本同级目录找这两颗源字体。
"""
import argparse
import io
import os
import sys

from fontTools import subset
from fontTools.ttLib import TTFont
from fontTools.merge import Merger

HERE = os.path.dirname(os.path.abspath(__file__))
UI = os.path.normpath(os.path.join(HERE, "..", "..", "components", "app_ui", "ui", "fonts"))
SRC_SC = os.path.join(UI, "NotoSansSC-Regular.subset.ttf")  # gen_zh_subset.py 的产物
OLD_CHARSET = os.path.join(UI, "zh_charset.txt")            # gen_zh_subset.py 的产物
OUT_TTF = os.path.join(UI, "MosaicoSans.subset.ttf")
OUT_CHARSET = os.path.join(UI, "mosaico_charset.txt")

# 布局表在位图烘焙里没用（按字符取字形，不做整形），多字体合并又最容易在
# GSUB/GPOS 上撞车。提前丢掉，merge 只剩 glyf/cmap/hmtx 这些纯几何表。
DROP = [
    "GSUB", "GPOS", "GDEF", "BASE", "STAT", "JSTF", "MATH", "morx", "kern",
    "VORG", "vhea", "vmtx", "DSIG", "LTSH", "VDMX", "hdmx", "gasp", "prep",
    "fpgm", "cvt ", "avar", "fvar", "gvar", "HVAR", "VVAR", "MVAR",
    # name 不能删：Merger 要读 name 表 ID 4（full name）给输入字体命名
]

# 译文里真会出现的标点：弯引号、破折号、省略号、欧元（报价格式里会有）
EXTRA_PUNCT = "\u2018\u2019\u201a\u201c\u201d\u201e\u2013\u2014\u2026\u20ac"
# 拉丁补充区 + 拉丁扩展 A：法/西/波/德/葡/捷 的带音标字母一网打尽
LATIN_RANGE = "".join(chr(c) for c in range(0xA1, 0x180))
# 屏上原有的中文标点必须已在字库里，这里做自检（曾经全站没验过）
CJK_PUNCT = "，。？！：；、（）《》“”‘’…—"

COPYRIGHT = (
    "(c) 2014-2021 Adobe (http://www.adobe.com/), with Reserved Font Name 'Source'. "
    "Copyright 2022 The Noto Project Authors "
    "(https://github.com/notofonts/latin-greek-cyrillic). "
    "Modified: subsetted and merged for the Mosaico interpreter device "
    "(CJK + KS X 1001 Hangul + Latin-1/Ext-A)."
)
LICENSE = (
    "This Font Software is licensed under the SIL Open Font License, Version 1.1. "
    "This Font Software is distributed on an \"AS IS\" BASIS, WITHOUT WARRANTIES OR "
    "CONDITIONS OF ANY KIND, either express or implied. See http://scripts.sil.org/OFL"
)


def ksx1001_hangul():
    """KS X 1001（EUC-KR）里的 2350 个预组合韩文音节。

    直接从 Python 内置的 euc_kr 编码表枚举，不依赖外部词表——
    这正是韩国标准里"常用字"的定义，覆盖日常文本约 99.9%。
    """
    out = set()
    for hi in range(0xA1, 0xFF):
        for lo in range(0xA1, 0xFF):
            try:
                ch = bytes([hi, lo]).decode("euc_kr")
            except Exception:
                continue
            if 0xAC00 <= ord(ch) <= 0xD7A3:
                out.add(ch)
    return "".join(sorted(out))


def load_clean(path):
    f = TTFont(path)
    for t in DROP:
        if t in f:
            del f[t]
    return f


def subset_to(font, text):
    opts = subset.Options()
    opts.drop_tables += DROP
    opts.layout_features = []
    opts.name_IDs = ["*"]
    opts.notdef_outline = True
    opts.recalc_bounds = True
    sub = subset.Subsetter(options=opts)
    sub.populate(text=text)
    sub.subset(font)
    return font


def rename(font, family, full, description):
    name = font["name"]
    for rec in list(name.names):
        if rec.nameID in (1, 3, 4, 6, 16, 17, 18, 20, 21, 22):
            name.removeNames(rec.nameID, rec.platformID, rec.platEncID, rec.langID)
    name.setName(family, 1, 3, 1, 0x409)
    name.setName("Regular", 2, 3, 1, 0x409)
    name.setName(f"{family} Regular", 3, 3, 1, 0x409)
    name.setName(full, 4, 3, 1, 0x409)
    name.setName("Version 1.000; Mosaico subset", 5, 3, 1, 0x409)
    name.setName(family, 6, 3, 1, 0x409)
    name.setName(COPYRIGHT, 0, 3, 1, 0x409)
    name.setName(LICENSE, 13, 3, 1, 0x409)
    name.setName("http://scripts.sil.org/OFL", 14, 3, 1, 0x409)
    name.setName(description, 10, 3, 1, 0x409)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--kr", default=os.path.join(HERE, "NotoSansKR-Regular.ttf"))
    ap.add_argument("--latin", default=os.path.join(HERE, "NotoSans-Regular.ttf"))
    args = ap.parse_args()

    for p in (SRC_SC, OLD_CHARSET, args.kr, args.latin):
        if not os.path.exists(p):
            raise SystemExit(f"缺源文件: {p}")

    charset = io.open(OLD_CHARSET, encoding="utf-8").read()
    hangul = ksx1001_hangul()

    sc = load_clean(SRC_SC)
    sc_cmap = set(sc.getBestCmap().keys())
    bad = [c for c in CJK_PUNCT if ord(c) not in sc_cmap]
    print(f"[源1] 中文字体 {len(sc_cmap)} 字形；中文标点自检: "
          f"{'全部在位' if not bad else '缺 ' + ''.join(bad)}")

    kr = load_clean(args.kr)
    kr_cmap = set(kr.getBestCmap().keys())
    miss = [c for c in hangul if ord(c) not in kr_cmap]
    if miss:
        raise SystemExit(f"NotoSansKR 缺 {len(miss)} 个音节: {''.join(miss[:10])}")
    subset_to(kr, hangul)
    print(f"[源2] 韩文 {len(kr.getBestCmap())} 字形（KS X 1001 共 {len(hangul)} 音节）")

    latin = load_clean(args.latin)
    latin_cmap = set(latin.getBestCmap().keys())
    lat_text = LATIN_RANGE + EXTRA_PUNCT
    miss = [c for c in lat_text if ord(c) not in latin_cmap]
    if miss:
        raise SystemExit(f"NotoSans 缺 {len(miss)} 个字符: {''.join(miss[:10])}")
    subset_to(latin, lat_text)
    print(f"[源3] 拉丁 {len(latin.getBestCmap())} 字形")

    ups = {f["head"].unitsPerEm for f in (sc, kr, latin)}
    if len(ups) != 1:
        raise SystemExit(f"unitsPerEm 不一致，无法合并: {ups}")

    # 顺序有意义：cmap 冲突时前面的优先。SC 最前，ASCII 与汉字沿用现有字形。
    # Merger 只吃文件路径，所以三份子集先落临时文件。
    paths = []
    for tag, f in (("sc", sc), ("kr", kr), ("latin", latin)):
        p = os.path.join(HERE, f"._part_{tag}.ttf")
        f.save(p)
        paths.append(p)
    merged = Merger().merge(paths)
    for p in paths:
        os.remove(p)

    mcmap = merged.getBestCmap()
    lost = ([chr(c) for c in sc_cmap if c not in mcmap]
            + [c for c in hangul if ord(c) not in mcmap]
            + [c for c in lat_text if ord(c) not in mcmap])
    print(f"[合并] {len(mcmap)} 字形，丢字 {len(lost)}")
    if lost:
        print("       样例:", "".join(lost[:30]))
        raise SystemExit("合并有丢字，停下来查")

    rename(merged,
           "Mosaico Sans",
           "Mosaico Sans Subset",
           "Subset of Noto Sans SC + Noto Sans KR (KS X 1001 syllables) + Noto Sans "
           "(Latin-1/Latin Ext-A) for the Mosaico interpreter device 480x480 panel. "
           "Generated by tools/fonts/merge_ui_font.py")
    merged.save(OUT_TTF)

    seen, uniq = set(), []
    for ch in charset + hangul + lat_text:
        if ch not in seen:
            seen.add(ch)
            uniq.append(ch)
    io.open(OUT_CHARSET, "w", encoding="utf-8").write("".join(uniq))

    print(f"[输出] {os.path.basename(OUT_TTF)}  {os.path.getsize(OUT_TTF):,} 字节")
    print(f"[输出] {os.path.basename(OUT_CHARSET)}  {len(uniq):,} 字符  "
          f"{os.path.getsize(OUT_CHARSET):,} 字节")
    print(f"[预估] 烘出来的字模约 {len(mcmap) * 361 / 1024 / 1024:.2f} MB"
          f"（经验值 361 字节/字形 @18px）")


if __name__ == "__main__":
    sys.exit(main())
