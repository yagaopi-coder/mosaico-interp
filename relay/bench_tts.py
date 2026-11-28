# -*- coding: utf-8 -*-
"""测 TTS 首包时间（TTFA）与流式解码能力。

关键问题：edge-tts 合成一句 3.4 s 的语音总耗时 ~1.4 s。
如果能把"边收边解码边下发"做起来，这 1.4 s 就藏在播放时间里，不计入交互延迟。
所以这里量三个点：首块 mp3、首帧 PCM、全部完成。

    python3 bench_tts.py ["text"] [voice]
"""

import asyncio
import sys
import time

import av
import edge_tts

VOICE = "en-US-AriaNeural"
SR = 16000


async def measure(text, voice):
    t0 = time.monotonic()
    ttfa = None
    first_pcm = None
    total_pcm = 0
    chunks = 0
    packets = 0

    # 流式解码：一个常驻 codec，收到多少喂多少
    codec = av.CodecContext.create("mp3", "r")
    resampler = av.AudioResampler(format="s16", layout="mono", rate=SR)

    async for chunk in edge_tts.Communicate(text, voice).stream():
        if chunk["type"] != "audio":
            continue
        chunks += 1
        data = chunk["data"]
        if ttfa is None:
            ttfa = (time.monotonic() - t0) * 1000
        for packet in codec.parse(data):
            packets += 1
            for frame in codec.decode(packet):
                for rframe in resampler.resample(frame):
                    if first_pcm is None:
                        first_pcm = (time.monotonic() - t0) * 1000
                    total_pcm += rframe.samples * 2  # s16 单声道，2 字节/样本

    total = (time.monotonic() - t0) * 1000
    return ttfa, first_pcm, total, chunks, packets, total_pcm


def fmt(v):
    return f"{v:6.0f}" if v is not None else "   n/a"


def main():
    text = sys.argv[1] if len(sys.argv) > 1 else "The delivery date for this item is next Friday."
    voice = sys.argv[2] if len(sys.argv) > 2 else VOICE
    for i in range(3):
        ttfa, first_pcm, total, chunks, packets, pcm = asyncio.run(measure(text, voice))
        print(
            f"#{i + 1} ttfa={fmt(ttfa)} ms  first_pcm={fmt(first_pcm)} ms  "
            f"total={fmt(total)} ms  chunks={chunks} pkts={packets} "
            f"pcm={pcm / 2 / SR:.2f}s"
        )
    print(f"voice={voice}  text={text}")


if __name__ == "__main__":
    main()
