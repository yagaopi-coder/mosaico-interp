"""Generate the Ideas device icon source (512x512 RGBA).

The packager normalises whatever it is given into a 64x64 RGBA PNG, so this
script draws large and lets the packager downscale. Drawn at 512 with a 4x
supersample so the curves stay smooth after the 8x reduction to 64.

Run:  python assets/release/make_icon.py
"""

from __future__ import annotations

import pathlib

from PIL import Image, ImageDraw

S = 512
SS = 4  # supersample factor
W = S * SS

OUT = pathlib.Path(__file__).with_name("icon.png")

TOP = (58, 124, 246)     # #3A7CF6
BOTTOM = (23, 74, 189)   # #174ABD


def rounded_mask(size: int, radius: int) -> Image.Image:
    m = Image.new("L", (size, size), 0)
    ImageDraw.Draw(m).rounded_rectangle((0, 0, size - 1, size - 1), radius, fill=255)
    return m


def gradient(size: int) -> Image.Image:
    g = Image.new("RGB", (1, size))
    px = g.load()
    for y in range(size):
        t = y / (size - 1)
        px[0, y] = tuple(round(TOP[i] + (BOTTOM[i] - TOP[i]) * t) for i in range(3))
    return g.resize((size, size), Image.BICUBIC)


def main() -> None:
    canvas = gradient(W)
    icon = Image.new("RGBA", (W, W), (0, 0, 0, 0))
    icon.paste(canvas, (0, 0), rounded_mask(W, int(W * 0.22)))

    d = ImageDraw.Draw(icon)
    white = (255, 255, 255, 255)
    dim = (255, 255, 255, 150)

    # --- microphone body -------------------------------------------------
    bw, bh = int(W * 0.20), int(W * 0.34)
    bx, by = (W - bw) // 2, int(W * 0.16)
    d.rounded_rectangle((bx, by, bx + bw, by + bh), radius=bw // 2, fill=white)

    # --- cradle arc under the mic ---------------------------------------
    aw = int(W * 0.40)
    ax, ay = (W - aw) // 2, int(W * 0.34)
    d.arc((ax, ay, ax + aw, ay + aw), start=0, end=180, fill=white,
          width=int(W * 0.045))

    # --- stem and base ---------------------------------------------------
    sw = int(W * 0.045)
    cy = ay + aw // 2
    d.rectangle(((W - sw) // 2, cy, (W + sw) // 2, int(W * 0.80)), fill=white)
    d.rounded_rectangle((int(W * 0.36), int(W * 0.80), int(W * 0.64), int(W * 0.855)),
                        radius=sw // 2, fill=white)

    # --- two outgoing arcs: sound leaving the device ---------------------
    r1 = int(W * 0.30)
    d.arc((int(W * 0.09), int(W * 0.20), int(W * 0.09) + r1, int(W * 0.20) + r1 * 2),
          start=120, end=240, fill=dim, width=int(W * 0.032))
    r2 = int(W * 0.30)
    d.arc((int(W * 0.91) - r2, int(W * 0.20), int(W * 0.91), int(W * 0.20) + r2 * 2),
          start=-60, end=60, fill=dim, width=int(W * 0.032))

    icon = icon.resize((S, S), Image.LANCZOS)
    icon.save(OUT, "PNG", optimize=True)
    print(f"wrote {OUT} {icon.size} {icon.mode} {OUT.stat().st_size} bytes")


if __name__ == "__main__":
    main()
