# -*- coding: utf-8 -*-
"""诊断工具：edge-tts 合成 → MP3 解码成 16k 单声道 PCM → 送 ASR，分段计时。

用来在没有真机、没人说话的情况下验证 TTS/ASR 两段是否可用以及各占多少毫秒。
不参与设备链路，随便跑。

    python3 tts_asr_probe.py "各位好，今天的会议改到下午三点。" zh
    python3 tts_asr_probe.py "Ship the goods before Friday." en
"""

import asyncio
import io
import json
import struct
import sys
import time
import urllib.request

import av
import edge_tts

ASR_URL = "http://127.0.0.1:8901/asr"
VOICE_ZH = "zh-CN-XiaoxiaoNeural"
VOICE_EN = "en-US-AriaNeural"
SR = 16000


def synth(text, voice):
    t0 = time.monotonic()
    buf = bytearray()

    async def run():
        async for chunk in edge_tts.Communicate(text, voice).stream():
            if chunk["type"] == "audio":
                buf.extend(chunk["data"])

    asyncio.run(run())
    return bytes(buf), time.monotonic() - t0


def frame_bytes(frame):
    """PyAV 19 删了 AudioFrame.to_bytes()；s16 是 packed 格式，plane[0] 就是裸 PCM。"""
    return bytes(frame.planes[0])


def mp3_to_pcm(mp3):
    """MP3 → 16 kHz 单声道 s16le。AV 自带解码器，不用装系统 ffmpeg。"""
    t0 = time.monotonic()
    resampler = av.AudioResampler(format="s16", layout="mono", rate=SR)
    out = bytearray()
    with av.open(io.BytesIO(mp3), mode="r") as container:
        for frame in container.decode(audio=0):
            for rframe in resampler.resample(frame):
                out.extend(frame_bytes(rframe))
        for rframe in resampler.resample(None):
            out.extend(frame_bytes(rframe))
    return bytes(out), time.monotonic() - t0


def wrap_wav(pcm):
    hdr = (
        b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVEfmt "
        + struct.pack("<IHHIIHH", 16, 1, 1, SR, SR * 2, 2, 16)
        + b"data" + struct.pack("<I", len(pcm))
    )
    return hdr + pcm


def post_asr(wav_bytes, lang):
    boundary = "----mosaicoprobe"
    head = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="language"\r\n\r\n{lang}\r\n'
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
        f'filename="a.wav"\r\nContent-Type: audio/wav\r\n\r\n'
    ).encode()
    body = head + wav_bytes + f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(
        ASR_URL, data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    t0 = time.monotonic()
    with urllib.request.urlopen(req, timeout=120) as resp:
        data = json.loads(resp.read())
    return data, time.monotonic() - t0


def main():
    text = sys.argv[1] if len(sys.argv) > 1 else "各位好，今天的会议改到下午三点。"
    lang = sys.argv[2] if len(sys.argv) > 2 else "zh"
    voice = VOICE_ZH if lang == "zh" else VOICE_EN

    mp3, t_tts = synth(text, voice)
    pcm, t_dec = mp3_to_pcm(mp3)
    data, t_asr = post_asr(wrap_wav(pcm), lang)

    print(f"input      : {text}")
    print(f"tts        : {t_tts * 1000:6.0f} ms  ({len(mp3)} B mp3)")
    print(f"decode     : {t_dec * 1000:6.0f} ms  ({len(pcm) / 2 / SR:.2f} s pcm, "
          f"{len(pcm)} B)")
    print(f"asr        : {t_asr * 1000:6.0f} ms")
    print(f"asr text   : {data.get('text')!r}  (lang={data.get('language')}, "
          f"dur={data.get('duration')})")
    print(f"SUM tts+asr: {(t_tts + t_asr) * 1000:6.0f} ms  ← 不含 MT 与网络")
    ok = data.get("text", "").strip() != ""
    print("RESULT     :", "OK" if ok else "EMPTY TRANSCRIPT")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
