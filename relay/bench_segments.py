"""用真机录下的碎片做回归，判断「听不懂」是断句的锅还是模型的锅。

中继加了 `--dump-dir` 之后，每一段被送去 ASR 的 PCM 都会落成 wav，文件名带
结束时间戳与段内峰值：`seg0014_rms00506_1795864283.wav`。有了这些碎片就能做
两件事，而这两件事的结论完全不同：

1. **按时间戳拼回去**再送 ASR。如果拼起来能听懂，说明模型没问题，是断句把
   一句话切碎了——那就在 relay_server.py 里修断句参数。
2. **单段直接送**。如果碎片单送也听不懂、拼起来还是听不懂，说明是模型能力
   不够（base 对真人语音 + 远场麦克风就是这样），换模型才有用。

同一次运行还会做「有提示词 / 无提示词」对照。提示词是幻觉的诱因之一：音频里
听不清的部分会被它按提示词的风格补出来，所以线上表现会随提示词内容漂移。

用法：
    python relay/bench_segments.py --dir .tmp/dumps
    python relay/bench_segments.py --dir .tmp/dumps --gap 1.0 --expect "句子1|句子2"
"""

from __future__ import annotations

import argparse
import glob
import io
import json
import os
import re
import sys
import urllib.request
import wave

from relay_pipeline import ASR_PROMPT, wrap_wav

ASR_URL = os.environ.get("MOSAICO_ASR_URL", "http://111.111.111.168:8901/asr")
SR = 16000

NAME_RE = re.compile(r"seg(\d+)_rms(\d+)_(\d+)\.wav$")


def read_wav(path: str) -> bytes:
    with wave.open(path, "rb") as w:
        if w.getnchannels() != 1 or w.getsampwidth() != 2 or w.getframerate() != SR:
            raise SystemExit(f"{path}: 期望 16k/mono/s16，实际 {w.getframerate()}/"
                             f"{w.getnchannels()}ch/{w.getsampwidth() * 8}bit")
        return w.readframes(w.getnframes())


def load(dirpath: str) -> list[dict]:
    segs = []
    for path in sorted(glob.glob(os.path.join(dirpath, "seg*.wav"))):
        m = NAME_RE.search(os.path.basename(path))
        if not m:
            continue
        pcm = read_wav(path)
        dur = len(pcm) / 2 / SR
        end = int(m.group(3))
        segs.append({
            "name": os.path.basename(path),
            "pcm": pcm,
            "dur": dur,
            "peak": int(m.group(2)),
            "start": end - dur,
            "end": float(end),
        })
    segs.sort(key=lambda s: s["start"])
    return segs


def group(segs: list[dict], gap: float) -> list[list[dict]]:
    """间隔小于 gap 秒的相邻段视为同一句（中间那段静音被断句器丢掉了）。"""
    out: list[list[dict]] = []
    for s in segs:
        if out and s["start"] - out[-1][-1]["end"] < gap:
            out[-1].append(s)
        else:
            out.append([s])
    return out


def join(grouped: list[dict], pad: float) -> bytes:
    """拼回连续 PCM。段间补一小段静音，长度取真实间隔的八成但不超过 pad 秒。

    间隔本身就是断句器判成静音的地方，全补回去等于把"停顿"还原；但补太长会让
    模型误以为一句话结束了，所以封顶。
    """
    buf = bytearray()
    for i, s in enumerate(grouped):
        if i:
            real = s["start"] - grouped[i - 1]["end"]
            fill = min(max(real, 0.0) * 0.8, pad)
            buf += b"\x00\x00" * int(fill * SR)
        buf += s["pcm"]
    return bytes(buf)


def transcribe(pcm: bytes, prompt: str, language: str = "zh") -> dict:
    boundary = "----mosaico"
    body = io.BytesIO()

    def field(name: str, value: str) -> None:
        body.write(f"--{boundary}\r\n".encode())
        body.write(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
        body.write(value.encode() + b"\r\n")

    field("language", language)
    field("initial_prompt", prompt)
    body.write(f"--{boundary}\r\n".encode())
    body.write(
        b'Content-Disposition: form-data; name="file"; filename="a.wav"\r\n'
        b"Content-Type: audio/wav\r\n\r\n"
    )
    body.write(wrap_wav(pcm))
    body.write(f"\r\n--{boundary}--\r\n".encode())

    req = urllib.request.Request(
        ASR_URL,
        data=body.getvalue(),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        return json.loads(resp.read().decode())


def norm(text: str) -> str:
    return re.sub(r"[，。、？！,.\s]", "", text or "")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True, help="--dump-dir 落盘的目录")
    ap.add_argument("--gap", type=float, default=1.2,
                    help="间隔小于这个秒数视为同一句（默认 1.2）")
    ap.add_argument("--pad", type=float, default=0.35,
                    help="拼接时补静音的上限（默认 0.35 秒）")
    ap.add_argument("--expect", default="",
                    help="当时说的话，用 | 分隔，用来算命中率")
    args = ap.parse_args()

    segs = load(args.dir)
    if not segs:
        raise SystemExit(f"{args.dir} 里没有 seg*.wav")

    span = segs[-1]["end"] - segs[0]["start"]
    speech = sum(s["dur"] for s in segs)
    print(f"共 {len(segs)} 段，时间跨度 {span:.1f} s，其中有人声 {speech:.1f} s"
          f"（{speech / span * 100:.0f}%）\n")

    print("  #   开始     时长   峰值   距上一段")
    for i, s in enumerate(segs):
        gap = s["start"] - segs[i - 1]["end"] if i else 0.0
        flag = "  " if i == 0 or gap < args.gap else " |"
        print(f"{flag}{i + 1:3d}  {s['start'] % 1000:6.1f}  {s['dur']:5.2f}  "
              f"{s['peak']:5d}  {gap:6.2f}")

    groups = group(segs, args.gap)
    print(f"\n按 {args.gap}s 间隔归并 → {len(groups)} 句/组")

    prompt = ASR_PROMPT.get("zh", "")
    expect = [e for e in args.expect.split("|") if e]

    print("\n=== 拼回整句后送 ASR ===")
    for gi, g in enumerate(groups, 1):
        pcm = join(g, args.pad)
        dur = len(pcm) / 2 / SR
        if dur < 0.6:
            print(f"[{gi}] {dur:.2f}s 太短，跳过")
            continue
        for label, p in (("有提示词", prompt), ("无提示词", "")):
            try:
                res = transcribe(pcm, p)
                got = (res.get("text") or "").strip()
                ms = res.get("ms", 0)
            except Exception as exc:  # noqa: BLE001 - 排查工具，报错也要继续跑
                print(f"[{gi}] {label}: 请求失败 {exc}")
                continue
            print(f"[{gi}] {dur:5.2f}s {len(g)}段 {label} {ms:5.0f}ms → {got!r}")

    if expect:
        whole = join(segs, args.pad)
        print(f"\n=== 全部 {len(segs)} 段拼成一整段（{len(whole) / 2 / SR:.1f}s）===")
        for label, p in (("有提示词", prompt), ("无提示词", "")):
            got = (transcribe(whole, p).get("text") or "").strip()
            hit = sum(1 for e in expect if norm(e) in norm(got))
            print(f"{label}: {got!r}")
            print(f"        命中 {hit}/{len(expect)} 句期望内容")

    print(f"\n=== 单段直送（无提示词，看 base 拿碎片能听出什么）===")
    for i, s in enumerate(segs, 1):
        if s["dur"] < 0.45:
            print(f"  #{i:2d} {s['dur']:.2f}s 过短，线上会被 --min-segment-frames 丢掉")
            continue
        try:
            got = (transcribe(s["pcm"], "").get("text") or "").strip()
        except Exception as exc:  # noqa: BLE001
            got = f"<失败 {exc}>"
        print(f"  #{i:2d} {s['dur']:.2f}s peak={s['peak']:5d} → {got!r}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
