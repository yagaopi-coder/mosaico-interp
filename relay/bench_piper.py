# -*- coding: utf-8 -*-
"""测本地 piper 合成的首块与总时长，并验证 22050→16000 重采样代价。

piper 默认输出 22.05 kHz，设备只吃 16 kHz 单声道 s16，必须重采样。

    python3 bench_piper.py ["text"]
"""

import io
import sys
import time

import av
from piper import PiperVoice

MODEL = "/home/bona/relay/voices/en_US-lessac-medium.onnx"
SR_OUT = 16000


def to_pcm16k(pcm, src_rate, channels=1):
    """把 piper 的 s16 原始 PCM 重采样成 16 kHz 单声道。"""
    t0 = time.monotonic()
    frame = av.AudioFrame(format="s16", layout="mono" if channels == 1 else "stereo",
                          samples=len(pcm) // 2 // channels)
    frame.sample_rate = src_rate
    frame.planes[0].update(pcm)
    resampler = av.AudioResampler(format="s16", layout="mono", rate=SR_OUT)
    out = bytearray()
    for rframe in resampler.resample(frame):
        out.extend(bytes(rframe.planes[0]))
    for rframe in resampler.resample(None):
        out.extend(bytes(rframe.planes[0]))
    return bytes(out), time.monotonic() - t0


def main():
    text = sys.argv[1] if len(sys.argv) > 1 else "The delivery date for this item is next Friday."

    t0 = time.monotonic()
    voice = PiperVoice.load(MODEL)
    print(f"load voice: {(time.monotonic() - t0) * 1000:.0f} ms")

    for i in range(3):
        t0 = time.monotonic()
        first = None
        pcm = bytearray()
        rate = 0
        for chunk in voice.synthesize(text):
            if first is None:
                first = (time.monotonic() - t0) * 1000
            pcm.extend(chunk.audio_int16_bytes)
            rate = chunk.sample_rate
        total = (time.monotonic() - t0) * 1000
        resampled, t_rs = to_pcm16k(bytes(pcm), rate)
        print(
            f"#{i + 1} first={first:6.0f} ms  synth={total:6.0f} ms  "
            f"rate={rate}  raw={len(pcm) / 2 / rate:.2f}s  "
            f"resample={t_rs * 1000:5.1f} ms -> {len(resampled) / 2 / SR_OUT:.2f}s @16k"
        )
    print(f"text={text}")


if __name__ == "__main__":
    main()
