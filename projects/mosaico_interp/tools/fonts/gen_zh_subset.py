#!/usr/bin/env python3
"""生成中文字符集语料，并从完整字体裁出与之严格一致的子集字体。

为什么必须有这个脚本
--------------------
ESP-GSP 是提前编译（AOT）框架：`gspc` 在构建期把字形烘成位图，烘焙范围由
场景里的 `font_charset` / `font_charset_file` 决定。字号 n 的汉字约占 n² 字节
（8 位反锯齿），所以「全字库」放不进 `ui_apps` 分区（1 MiB）。

于是这里定一条口径：**常用字按语料频次取前 N 个**，字符集与字体子集由同一次
运行产出，两者永远不会走偏（走偏的表现是 `gspc` 报缺字形，或运行时空框）。

用法
----
    python tools/fonts/gen_zh_subset.py --source /path/to/NotoSansSC-VF.ttf

`--source` 是完整的 Noto Sans SC（SIL OFL 1.1，需自行下载，不进仓库：可变字体
17 MB）。缺字重轴会先固定到 wght=400 再裁子集。

输出
----
    components/app_ui/ui/fonts/zh_charset.txt              字符语料（font_charset_file）
    components/app_ui/ui/fonts/NotoSansSC-Regular.subset.ttf  子集字体（场景 font）

依赖：`pip install wordfreq fonttools`
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# 界面上一定会出现的非汉字字符：ASCII 可打印区 + 中文标点 + 常见符号。
# 缺一个就会在屏上变成空白，所以宁可多带。
ASCII = "".join(chr(c) for c in range(0x20, 0x7F))
# 末尾的 → 是语言对标签用的（「普→粤」「粤→普」）。屏上只有这一处需要箭头，
# 但缺了就是一个空框，比显示错字更让人困惑。
PUNCT = "　，。、？！：；“”‘’（）《》〈〉【】—…·％℃×±°→"
CJK_BASE = "〇々"
# 假名。加日语方向后字幕里会出现假名，一个字都不能少——缺字形就是空白框，
# 18 px 下和"这一行没渲染出来"完全没法区分。Noto Sans SC 覆盖 188/190（缺 U+30FB
# 之外的个别符号，本身也不出现在正常句子里）。
KANA = "".join(chr(c) for c in range(0x3041, 0x3100))

# 车间领域词表：通用词频里排不进前 2048，但在这里天天要说。
# 「铣」「螺」这类字单独看频次很低（全藏在「铣床」「螺纹」里），
# 不显式列出来，屏上就是一个空框——对干活的人来说比显示错字更糟。
# 加词就是加字，从字频末位等量替换，总字数不变、体积不变。
DOMAIN_WORDS = """
机加工 车间 机床 铣床 车床 磨床 钻床 镗床 锯床 龙门 龙门铣 立加 卧加 加工中心 数控
主轴 进给 转速 切削 冷却 润滑 铁屑 排屑 夹具 卡盘 刀柄 铣刀 车刀 钻头 丝锥 板牙 铰刀
螺纹 螺孔 螺栓 螺母 垫片 弹簧垫 键槽 花键 齿轮 轴承 法兰 端面 外圆 内孔 平面 台阶 槽
倒角 圆角 毛刺 去毛刺 打磨 抛光 喷砂 公差 配合 过盈 间隙 超差 偏差 尺寸 标注 剖面 节点
图纸 图号 版本 修订 明细 材料 材质 料厚 余量 毛坯 下料 备料 领料 补料 退料 来料 库存
在制 完工 报工 派工 外协 计件 工时 排产 机台 白班 夜班 加班 班次 首件 巡检 抽检 检验
合格 不合格 返工 返修 报废 让步 让步接收 测量 卡尺 千分尺 塞规 三坐标 量具 报告 记录
焊缝 焊接 焊条 坡口 折弯 剪板 冲压 钣金 热处理 淬火 调质 渗碳 发黑 镀锌 喷漆 装配 组装
发货 送货 提货 装箱 木箱 托盘 清单 物流 快递 到货 签收 报价 客户 供应商 采购 合同 发票
税率 付款 项目 订单 交期 数量 质量 工艺 流程 标准 规范 安全 现场 老板 经理 主管 师傅
同事 上午 下午 中午 晚上 明天 后天 昨天 下周 本周 周末 会议 开会 电话 微信 确认 回传
粤语 粤 嘅 咗 唔 冇 喺 哋 乜 嘢 睇 揾 嗰 啲 佢 咁 噉 嚟 攞 瞓
"""

DEFAULT_HANZI = 2048


def load_hanzi(top: int) -> list[str]:
    """按**字频**取前 top 个汉字（去重、按权重降序）。

    坑：不能拿 `top_n_list` 里的单字词直接排序。词频表里「午」几乎不作为独立词出现，
    它的频次全藏在「上午/下午/中午」里面——第一版就是这么把「午」漏掉的，
    屏上直接是空白。所以这里把每个词的频次摊到它的每个字上再做排序。
    """
    try:
        from wordfreq import top_n_list, zipf_frequency
    except ImportError:  # pragma: no cover - 缺依赖时给可执行的提示
        sys.exit("需要 wordfreq：pip install wordfreq")

    weights: dict[str, float] = {}
    for word in top_n_list("zh", 60000):
        hanzi = [c for c in word if "\u4e00" <= c <= "\u9fff"]
        if not hanzi:
            continue
        # zipf 10^z 是相对频次；减 9 只为了让数字好读，不影响排序。
        share = 10.0 ** (zipf_frequency(word, "zh") - 9.0) / len(hanzi)
        for ch in hanzi:
            weights[ch] = weights.get(ch, 0.0) + share

    ranked = sorted(weights.items(), key=lambda kv: kv[1], reverse=True)
    total = sum(w for _, w in ranked)

    # 领域字优先占位，其余名额按字频补满；总字数不变，所以体积也不变。
    domain = [c for c in dict.fromkeys(DOMAIN_WORDS) if "\u4e00" <= c <= "\u9fff"]
    in_domain = set(domain)
    budget = max(0, top - len(domain))
    core = [(ch, w) for ch, w in ranked if ch not in in_domain][:budget]

    # 覆盖率按「通用字 + 领域字」的并集算：领域词里本来就有大量高频字
    # （车、机、工、件…），只统计通用那部分会把数字算低。
    picked = {ch for ch, _ in core} | in_domain
    covered = sum(w for ch, w in ranked if ch in picked) / total if total else 0.0
    extra = len(in_domain - {ch for ch, _ in ranked[:budget]})
    print(f"字频统计：通用 {len(ranked)} 字取 {budget} 个，领域字 {len(domain)} 个"
          f"（其中 {extra} 个是通用词频之外的），合计 {len(picked)}，"
          f"覆盖权重 {covered * 100:.2f}%")
    return [ch for ch, _ in core] + domain


def jis_kanji() -> str:
    """JIS X 0208 里的全部汉字（约 6355 个）。

    为什么要这份表：日语字幕用的字形里有一大半是**跟简体中文不同码位**的
    （図 U+56F3 vs 图 U+56FE、対 vs 对、実 vs 实），按中文词频取字永远取不到，
    屏上就是空框。而 JIS 的字符集在 Python 里现成——Shift-JIS 双字节能解出来的
    汉字就是 JIS X 0208 的汉字，不用外部词表也不用联网。

    全 CJK 基本区（2.1 万字）烘出来是 12.9 MiB，塞不进 16 MB flash 的机器；
    3.5 千中文常用字 + 6.4 千日文汉字的并集约 8 千字，18 px 下 2.6 MB 左右。
    """
    found: dict[int, str] = {}
    for lead in range(0x81, 0xF0):
        for trail in range(0x40, 0xFF):
            try:
                ch = bytes((lead, trail)).decode("shift_jis")
            except UnicodeDecodeError:
                continue
            if len(ch) == 1 and "一" <= ch <= "鿿":
                found[ord(ch)] = ch
    return "".join(found[cp] for cp in sorted(found))


def full_cjk(source: Path) -> str:
    """把字体里实际有的整个 CJK 基本区都纳入语料（约 2.1 万字）。

    这条路是给"中日双语"用的：日语字幕用的字形里，有一大半是跟简体中文
    不同码位的（図 U+56F3 / 图 U+56FE 是两个码点），靠中文词频永远取不到。
    分区扩到 9 MiB 之后放得下，就不用再按字频摊了——摊字频的代价是随机
    冒出一个空框，而空框在干活的人眼里就是"设备坏了"。
    """
    from fontTools.ttLib import TTFont

    font = TTFont(source, lazy=True)
    covered: set[int] = set()
    for table in font["cmap"].tables:
        covered |= set(table.cmap.keys())
    font.close()
    return "".join(chr(cp) for cp in sorted(covered) if 0x4E00 <= cp <= 0x9FFF)


def build_corpus(hanzi: int, source: Path = None, ja: bool = False) -> str:
    """ASCII → 标点 → 假名 → 汉字，逐段去重后拼成一份语料。

    source 给定时走"全 CJK 基本区"（中日双语用），否则按字频取 hanzi 个。
    """
    out: list[str] = []
    have: set[str] = set()
    if source is not None:
        hanzi_part = full_cjk(source)
    else:
        hanzi_part = "".join(load_hanzi(hanzi))
    if ja:
        hanzi_part += jis_kanji()
    for chunk in (ASCII, PUNCT, CJK_BASE, KANA, hanzi_part):
        for ch in chunk:
            if ch in have:
                continue
            have.add(ch)
            out.append(ch)
    return "".join(out)


def subset_font(source: Path, text: str, dest: Path, weight: int) -> None:
    """把可变字体定到指定字重，再裁成只含 text 中字符的静态子集。"""
    try:
        from fontTools import subset
        from fontTools.ttLib import TTFont
        from fontTools.varLib import instancer
    except ImportError:  # pragma: no cover
        sys.exit("需要 fonttools：pip install fonttools")

    font = TTFont(source)
    if "fvar" in font:
        # 可变字体先实例化：静态字体排版结果确定，体积也更小。
        axes = {a.axisTag: a.defaultValue for a in font["fvar"].axes}
        axes["wght"] = weight
        font = instancer.instantiateVariableFont(font, axes, inplace=False)
    font.save(dest.with_suffix(".stage.ttf"))

    options = subset.Options()
    options.name_IDs = ["*"]
    options.name_legacy = True
    options.notdef_outline = True
    options.recalc_bounds = True
    options.drop_tables += ["DSIG"]
    subsetter = subset.Subsetter(options=options)
    subsetter.populate(text=text)
    staged = TTFont(dest.with_suffix(".stage.ttf"))
    subsetter.subset(staged)
    staged.save(dest)
    dest.with_suffix(".stage.ttf").unlink()


def main() -> int:
    root = Path(__file__).resolve().parents[2]
    fonts = root / "components" / "app_ui" / "ui" / "fonts"

    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--source", type=Path, help="完整的 Noto Sans SC TTF/OTF")
    ap.add_argument("--hanzi", type=int, default=DEFAULT_HANZI,
                    help="汉字个数（只在没有 --full-cjk 时生效）")
    ap.add_argument("--ja", action="store_true",
                    help="并入 JIS X 0208 的 6355 个日文汉字（中日双语用）")
    ap.add_argument("--full-cjk", action="store_true",
                    help="收全部 CJK 基本区（约 2.1 万字，需 ui_apps ≥ 9 MiB）。"
                         "中日/中粤双语必须用这个：日文汉字有一大半是独立码位")
    ap.add_argument("--weight", type=int, default=400, help="可变字体的字重")
    ap.add_argument("--charset", type=Path, default=fonts / "zh_charset.txt")
    ap.add_argument("--font-out", type=Path, default=fonts / "NotoSansSC-Regular.subset.ttf")
    args = ap.parse_args()

    if args.full_cjk and not args.source:
        sys.exit("--full-cjk 需要同时给 --source：字表要从字体实际的 cmap 里取")
    text = build_corpus(args.hanzi, args.source if args.full_cjk else None, args.ja)
    args.charset.parent.mkdir(parents=True, exist_ok=True)
    args.charset.write_text(text, encoding="utf-8")
    hanzi_n = sum(1 for c in text if "\u4e00" <= c <= "\u9fff")
    print(f"charset {args.charset.name}: {len(text)} 个字符（汉字 {hanzi_n}），"
          f"{args.charset.stat().st_size} B")

    if args.source:
        subset_font(args.source, text, args.font_out, args.weight)
        print(f"font {args.font_out.name}: {args.font_out.stat().st_size} B")
    else:
        print("未给 --source，只更新了字符集（字体需另行生成才与语料一致）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
