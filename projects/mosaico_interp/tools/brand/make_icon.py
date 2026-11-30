#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成同传应用图标（可重复生成，不依赖外部素材）。

设计意图
--------
屏上的语言对标签是 #7FD1FF（青），界面底色是 #0B0E13，所以图标沿用同一套色。
图形只有一层意思：**双向**——上下两支箭头互为反向，一眼就是"翻译/同传"。
不写字——32 px 下写字只会变成一团糊。

（早先版本还在左下角画过"气泡尾巴"想再点明"说话"，但那个三角完全落在
圆角矩形内部，等于没画；真让它探出圆角又会让整块底板变成歪的。删掉更干净。）

为什么用代码画而不是导出位图：图标要出 512/256/128/64/48/32 六种尺寸和 .ico，
手工导一次以后改颜色就得重来；代码画是 4 倍超采样再降采样，边缘比 PIL 直接画
干净，且任何尺寸都能重出。

用法：
    python tools/brand/make_icon.py                 # 输出到 ../../assets/brand
    python tools/brand/make_icon.py --out D:/icons
"""

from __future__ import annotations

import argparse
from pathlib import Path

from PIL import Image, ImageDraw

# 与 components/app_ui/ui/main.json 里的配色保持一致
BG_TOP = (19, 26, 38)       # #131A26
BG_BOTTOM = (7, 10, 16)     # #070A10
ACCENT = (127, 209, 255)    # #7FD1FF  上箭头（去）
LIGHT = (234, 241, 250)     # #EAF1FA  下箭头（回）

SS = 4                      # 超采样倍数
SIZES = (512, 256, 128, 64, 48, 32)


def gradient(size: int) -> Image.Image:
    """竖直渐变。逐行画横线，512 px 只有 512 次，够快。"""
    img = Image.new("RGB", (size, size), BG_BOTTOM)
    draw = ImageDraw.Draw(img)
    for y in range(size):
        t = y / max(1, size - 1)
        color = tuple(round(BG_TOP[i] + (BG_BOTTOM[i] - BG_TOP[i]) * t) for i in range(3))
        draw.line([(0, y), (size, y)], fill=color)
    return img


def arrow(draw: ImageDraw.ImageDraw, x0: int, x1: int, y: int, thick: int, color):
    """水平箭头：圆头矩形做杆 + 三角做头。坐标是超采样后的像素。"""
    head = thick * 1.25           # 箭头三角的长度
    half = thick // 2
    sign = 1 if x1 > x0 else -1
    tip = x1
    neck = tip - sign * head
    # 杆（圆头，避免方角在 32 px 下显脏）
    draw.rounded_rectangle(
        (min(x0, neck), y - half, max(x0, neck), y + half),
        radius=half, fill=color,
    )
    # 头：以 neck 为底、tip 为尖，尖端圆一点
    draw.polygon(
        [(neck, y - round(half * 1.75)), (tip, y), (neck, y + round(half * 1.75))],
        fill=color,
    )
    # 尖端**不要**再补圆：早先在 tip 处画过一个 r=half/2 的圆想让尖角变钝，
    # 结果三角在尖端本来就很窄，圆鼓出一圈，256 px 下看着像"箭头末尾跟了个点"。
    return


def render(size: int) -> Image.Image:
    big = size * SS
    # 1) 圆角底：先画渐变，再用圆角蒙版裁
    base = gradient(big)
    mask = Image.new("L", (big, big), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, big - 1, big - 1),
                                           radius=round(big * 0.235), fill=255)

    canvas = Image.new("RGBA", (big, big), (0, 0, 0, 0))
    canvas.paste(base, (0, 0), mask)

    # 2) 双向箭头：上支向右（青），下支向左（浅）
    draw = ImageDraw.Draw(canvas)
    thick = round(big * 0.085)
    left = round(big * 0.24)
    right = round(big * 0.76)
    arrow(draw, left, right, round(big * 0.41), thick, ACCENT)
    arrow(draw, right, left, round(big * 0.60), thick, LIGHT)

    return canvas.resize((size, size), Image.LANCZOS)


def main() -> int:
    here = Path(__file__).resolve()
    # 工程根 = <repo>/projects/mosaico_interp/tools/brand/make_icon.py 上溯 4 层
    default_out = here.parents[4] / "assets" / "brand"
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", type=Path, default=default_out)
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)

    images = {}
    for size in SIZES:
        img = render(size)
        path = args.out / f"mosaico-interp-{size}.png"
        img.save(path)
        images[size] = img
        print(f"{path.name}: {path.stat().st_size} B")

    ico = args.out / "mosaico-interp.ico"
    images[256].save(ico, sizes=[(s, s) for s in (256, 128, 64, 48, 32)])
    print(f"{ico.name}: {ico.stat().st_size} B")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
