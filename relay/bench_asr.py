# -*- coding: utf-8 -*-
"""在 ASR 容器里跑参数矩阵，找出 1.1 s 到底是哪来的。

用法（容器内）：python /app/bench_asr.py
前提：/app/bench.wav 已由宿主机生成（16 kHz 单声道 s16）。
"""
import time

from faster_whisper import WhisperModel

PATH = "/app/bench.wav"


def run(model, label, **kw):
    t0 = time.monotonic()
    segs, info = model.transcribe(PATH, **kw)
    text = "".join(s.text for s in segs).strip()
    ms = (time.monotonic() - t0) * 1000
    print(f"{label:28s} {ms:7.0f} ms  {text}")
    return ms


def main():
    sizes = [s for s in ("small", "base") if s != "base" or True]
    for size in sizes:
        try:
            model = WhisperModel(size, device="cpu", compute_type="int8",
                                 download_root="/data")
        except Exception as exc:
            print(f"{size}: unavailable ({exc!r})")
            continue
        base = dict(language="zh", beam_size=1, condition_on_previous_text=False,
                    without_timestamps=True)
        run(model, f"{size} vad=on  (首次)", vad_filter=True, **base)
        run(model, f"{size} vad=on  (二次)", vad_filter=True, **base)
        run(model, f"{size} vad=off (二次)", vad_filter=False, **base)
        run(model, f"{size} vad=off beam=5", vad_filter=False,
            **{**base, "beam_size": 5})


if __name__ == "__main__":
    main()
