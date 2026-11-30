"""用「不在提示词里」的句子检验 ASR 是否真能听，而不是复读提示词。

背景：`ASR_PROMPT` 里的整句样例会被 whisper 当作风格样例，极端情况下静音/噪声
也会被它「补」成提示词里的句子。所以验证集必须和提示词完全不重合。

用法：python bench_asr_fresh.py [--count N]
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import sys
import urllib.request

import av
import edge_tts

from relay_pipeline import ASR_PROMPT, wrap_wav

ASR_URL = os.environ.get("MOSAICO_ASR_URL", "http://127.0.0.1:8901/asr")

# 与 relay_pipeline.ASR_PROMPT 完全不重合，且尽量贴近车间/日常口语
FRESH = [
    "今天车间有点热。",
    "把三号机床先停一下。",
    "客户下午要来看样品。",
    "这个月的产量比上月多了两成。",
    "刀片磨损太快要换新的。",
    "麻烦把门关一下风太大。",
    "上次那批货客户说有问题。",
    "你先去吃饭这边我盯着。",
]


def synth(text: str) -> bytes:
    """合成 16k 单声道 s16 PCM。edge-tts 只能落文件，这里改用 stream() 收字节。"""
    async def run() -> bytes:
        chunks = bytearray()
        async for piece in edge_tts.Communicate(text, "zh-CN-XiaoxiaoNeural").stream():
            if piece["type"] == "audio":
                chunks += piece["data"]
        return bytes(chunks)

    mp3 = asyncio.run(run())
    container = av.open(io.BytesIO(mp3))
    res = av.AudioResampler(format="s16", layout="mono", rate=16000)
    pcm = bytearray()
    for frame in container.decode(audio=0):
        for rf in res.resample(frame):
            pcm += bytes(rf.planes[0])
    for rf in res.resample(None):
        pcm += bytes(rf.planes[0])
    return bytes(pcm)


def transcribe(pcm: bytes, prompt: str) -> dict:
    boundary = "----mosaico"
    body = io.BytesIO()

    def field(name: str, value: str) -> None:
        body.write(f"--{boundary}\r\n".encode())
        body.write(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
        body.write(value.encode() + b"\r\n")

    field("language", "zh")
    field("initial_prompt", prompt)
    body.write(f"--{boundary}\r\n".encode())
    body.write(
        'Content-Disposition: form-data; name="file"; filename="a.wav"\r\n'
        "Content-Type: audio/wav\r\n\r\n".encode()
    )
    body.write(wrap_wav(pcm))
    body.write(f"\r\n--{boundary}--\r\n".encode())

    req = urllib.request.Request(
        ASR_URL,
        data=body.getvalue(),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode())


def main() -> int:

    prompt = ASR_PROMPT.get("zh", "")
    print(f"提示词 {len(prompt)} 字；验证集 {len(FRESH)} 句（与提示词无重合）\n")
    ok = 0
    for text in FRESH:
        pcm = synth(text)
        res = transcribe(pcm, prompt)
        got = (res.get("text") or "").strip()
        hit = got.replace("。", "").replace("，", "") == text.replace("。", "").replace("，", "")
        ok += 1 if hit else 0
        flag = "OK  " if hit else "差异"
        print(f"{flag} {res.get('ms', 0):5.0f} ms | 期望 {text}")
        if not hit:
            print(f"          实际 {got!r}")
    print(f"\n完全一致 {ok}/{len(FRESH)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
