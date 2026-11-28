# -*- coding: utf-8 -*-
"""测中转译延迟：首字（TTFT）与整句完成时间。

中转环节决定了"听到原文结束 → 开始合成译文"里的固定开销，
所以 TTFT 比总时长更关键。

    python3 bench_mt.py [文本]
"""

import json
import sys
import time
import urllib.request

URL = "http://127.0.0.1:8888/v1/chat/completions"
MODEL = "Qwen3.8-Flash-Next"

SYSTEM = (
    "You are a simultaneous interpreter. Translate the user's text into English. "
    "Output only the translation, no quotes, no explanation, no notes."
)


def call(text, stream=True, retries=1):
    body = {
        "model": MODEL,
        "messages": [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": text},
        ],
        "temperature": 0,
        "max_tokens": 256,
        "stream": stream,
        # 关键：顶层 enable_thinking 被忽略，必须塞进 chat_template_kwargs
        "chat_template_kwargs": {"enable_thinking": False},
    }
    req = urllib.request.Request(
        URL,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    t0 = time.monotonic()
    ttft = None
    parts = []
    with urllib.request.urlopen(req, timeout=120) as resp:
        if not stream:
            payload = json.loads(resp.read())
            total = (time.monotonic() - t0) * 1000
            return total, total, payload["choices"][0]["message"]["content"].strip()
        for raw in resp:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            chunk = line[5:].strip()
            if chunk == "[DONE]":
                break
            try:
                obj = json.loads(chunk)
            except json.JSONDecodeError:
                continue
            delta = obj["choices"][0].get("delta", {}).get("content")
            if delta:
                if ttft is None:
                    ttft = (time.monotonic() - t0) * 1000
                parts.append(delta)
    total = (time.monotonic() - t0) * 1000
    return ttft if ttft is not None else total, total, "".join(parts).strip()


def main():
    text = sys.argv[1] if len(sys.argv) > 1 else "这个件的交期是下周五。"
    for i in range(3):
        ttft, total, out = call(text)
        print(f"#{i + 1} ttft={ttft:6.0f} ms  total={total:6.0f} ms  -> {out}")
    print(f"input: {text}")


if __name__ == "__main__":
    main()
