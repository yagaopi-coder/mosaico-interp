"""伪装成设备推一句话，验证「断句有没有切掉半个句子」。

真机测试一轮太贵（要说、要等、还要人去听），所以这里自己造上行：用 edge-tts
合成一句话，把电平压到和实测一致（老板真声峰值 rms≈330，空场底噪≈13），
再按 40 ms 一帧推给中继，最后核对两件事：

1. **段时长 vs 原句时长**——段明显短于原句，就是断句把句子切了；
2. **ASR 原文 vs 期望**——顺便量出准确率。

用法：
    python bench_uplink.py --text "今天上午把三号机床转速调低一点，下午客户来验货"
    python bench_uplink.py --text "…" --peak-rms 3000     # 比真机响，做对照
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import os
import socket
import struct
import sys
import threading
import time

import av
import edge_tts
import numpy as np

MAGIC, VERSION = 0x4D, 1
TYPE_UP, TYPE_EVENT = 0x01, 0x10
DOWN_AUDIO = (0x02, 0x03)
HEADER = struct.Struct(">BBBBHH")
FRAME_MS, SR = 40, 16000
SAMPLES = SR * FRAME_MS // 1000
FRAME_BYTES = SAMPLES * 2


def encode(ftype: int, seq: int, payload: bytes = b"") -> bytes:
    return HEADER.pack(MAGIC, VERSION, ftype, 0, len(payload), seq & 0xFFFF) + payload


def synth(text: str) -> np.ndarray:
    async def run() -> bytes:
        buf = bytearray()
        async for piece in edge_tts.Communicate(text, "zh-CN-XiaoxiaoNeural").stream():
            if piece["type"] == "audio":
                buf += piece["data"]
        return bytes(buf)

    res = av.AudioResampler(format="s16", layout="mono", rate=SR)
    pcm = bytearray()
    for frame in av.open(io.BytesIO(asyncio.run(run()))).decode(audio=0):
        for rf in res.resample(frame):
            pcm += bytes(rf.planes[0])
    for rf in res.resample(None):
        pcm += bytes(rf.planes[0])
    return np.frombuffer(bytes(pcm), dtype=np.int16).astype(np.float32)


def trim(x: np.ndarray, thresh: float = 300.0) -> np.ndarray:
    loud = np.where(np.abs(x) > thresh)[0]
    if not len(loud):
        return x
    return x[max(0, loud[0] - 400): min(len(x), loud[-1] + 400)]


def frame_rms(x: np.ndarray) -> np.ndarray:
    n = len(x) // SAMPLES
    a = x[: n * SAMPLES].reshape(n, SAMPLES)
    return np.sqrt((a ** 2).mean(axis=1))


def report_downlink(pcm: bytes, arrivals: list[tuple[float, int]]) -> None:
    """量两件事，判断"呲呲啦啦"到底是音频本身的锅还是喂帧的锅。

    1. **喂帧抖动**：设备播放队列只有 4×40 ms=160 ms（`AUDIO_PLAY_QUEUE_DEPTH`），
       一帧 40 ms。喂得比实时慢，队列吃空；喂得比实时快，入队用 xQueueSend(...,0)
       会直接丢帧。两种都会变成爆音。所以看间隔分布的 p95 与最大间隔。
    2. **音频本身**：削顶（样本贴 ±32767）、相邻样本跳变（爆音边沿）、以及
       40 ms 帧边界处的跳变是否异常大（帧被丢/乱序的指纹）。
    """
    if not arrivals or not pcm:
        return
    gaps = np.array([(b[0] - a[0]) * 1000 for a, b in zip(arrivals, arrivals[1:])])
    if len(gaps):
        print(f"  喂帧间隔 ms: 中位 {np.median(gaps):.1f}  p95 {np.percentile(gaps, 95):.1f}  "
              f"最大 {gaps.max():.1f}")
        for limit in (60, 120, 200):
            n = int((gaps > limit).sum())
            if n:
                print(f"    超过 {limit} ms 的空档 {n} 处 ← 设备 160 ms 缓冲会被吃空")

    x = np.frombuffer(pcm, dtype=np.int16).astype(np.int32)
    clip = int((np.abs(x) >= 32760).sum())
    if clip:
        print(f"  削顶样本 {clip} 个 ← 音量过大或增益不当，会糊成嘶声")
    d = np.abs(np.diff(x))
    print(f"  相邻样本最大跳变 {d.max()}（满幅 32767）。"
          f"人声正常在几百到两千，上万就是爆音边沿")
    # 40 ms 帧边界处的跳变：明显高于整体均值说明帧被丢/错位
    step = SAMPLES
    bounds = np.array([d[i - 1] for i in range(step, len(x), step) if i - 1 < len(d)])
    if len(bounds):
        print(f"  帧边界跳变: 均值 {bounds.mean():.0f} / 最大 {bounds.max()}  "
              f"（整体均值 {d.mean():.0f}）")
    total = len(pcm) / 2 / SR
    print(f"  RMS {np.sqrt((x.astype(np.float64) ** 2).mean()):.0f}  峰值 {np.abs(x).max()}")

    try:
        import wave as _wave

        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".tmp", "down.wav")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with _wave.open(path, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(SR)
            w.writeframes(pcm)
        print(f"  已存 {os.path.normpath(path)}（{total:.2f}s）")
    except OSError as exc:
        print(f"  存 wav 失败: {exc}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default=os.environ.get("MOSAICO_RELAY_HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=8780)
    ap.add_argument("--text", required=True)
    ap.add_argument("--peak-rms", type=float, default=330.0,
                    help="把这段语音的电平压到该峰值帧 rms（真机实测≈330）")
    ap.add_argument("--noise", type=float, default=13.0, help="注入的白噪 rms（实测≈13）")
    ap.add_argument("--tail-ms", type=int, default=1200, help="说完补多少静音")
    ap.add_argument("--wait-s", type=float, default=25.0)
    args = ap.parse_args()

    x = trim(synth(args.text))
    # 按"峰值帧 rms"对齐真机电平：先算原来的峰值帧，再整体缩放
    cur = float(frame_rms(x).max()) or 1.0
    x = x * (args.peak_rms / cur)
    rng = np.random.default_rng(3)
    x = x + rng.normal(0, args.noise, len(x)).astype(np.float32)
    x = np.clip(x, -32768, 32767).astype(np.int16)
    speech_s = len(x) / SR
    print(f"上行 {speech_s:.2f}s  峰值帧rms={frame_rms(x.astype(np.float32)).max():.0f}  "
          f"底噪={args.noise:.0f}  共 {len(x) // SAMPLES} 帧")

    sock = socket.create_connection((args.host, args.port), timeout=10)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    events: list[dict] = []
    down = bytearray()
    last_down = [0.0]
    arrivals: list[tuple[float, int]] = []  # 每帧到达时刻与字节数，用来量喂帧抖动
    first_at = [0.0]
    stop = threading.Event()

    def reader() -> None:
        buf = bytearray()
        sock.settimeout(0.5)
        while not stop.is_set():
            try:
                chunk = sock.recv(4096)
            except (socket.timeout, OSError):
                continue
            if not chunk:
                return
            buf.extend(chunk)
            while len(buf) >= HEADER.size:
                _, _, ftype, _, plen, _ = HEADER.unpack_from(buf, 0)
                if len(buf) < HEADER.size + plen:
                    break
                payload = bytes(buf[HEADER.size:HEADER.size + plen])
                del buf[:HEADER.size + plen]
                if ftype in DOWN_AUDIO:
                    down.extend(payload)
                    last_down[0] = time.monotonic()
                    if first_at[0] == 0.0:
                        first_at[0] = last_down[0]
                    arrivals.append((last_down[0], len(payload)))
                elif ftype == TYPE_EVENT:
                    events.append(json.loads(payload.decode()))

    threading.Thread(target=reader, daemon=True).start()
    sock.sendall(encode(TYPE_EVENT, 0, json.dumps({
        "t": "hello", "proto": 1, "fw": "bench-uplink", "lang": ["zh", "en"],
        "caps": {"opus": False, "aec": False}}).encode()))
    time.sleep(0.2)

    seq = 0
    for i in range(0, len(x), SAMPLES):
        block = x[i:i + SAMPLES]
        if len(block) < SAMPLES:
            block = np.pad(block, (0, SAMPLES - len(block)))
        sock.sendall(encode(TYPE_UP, seq, block.tobytes()))
        seq += 1
        time.sleep(FRAME_MS / 1000)
    silent = b"\x00" * FRAME_BYTES
    for _ in range(args.tail_ms // FRAME_MS):
        sock.sendall(encode(TYPE_UP, seq, silent))
        seq += 1
        time.sleep(FRAME_MS / 1000)

    t0 = time.monotonic()
    while time.monotonic() - t0 < args.wait_s:
        if any(e.get("t") in ("mt", "empty", "error") for e in events):
            break
        time.sleep(0.05)
    # 下行音频是按 40 ms 帧实时推的，收到 mt 只是"开始播"：要等第一帧到、
    # 再等它消停，才能量出真实下行时长。早先直接判 now-last_down，首帧还没来
    # 就被当成"已经安静很久"，量出来永远是 0.00s。
    t_wait = time.monotonic()
    while last_down[0] == 0.0 and time.monotonic() - t_wait < 8.0:
        time.sleep(0.05)
    while time.monotonic() - last_down[0] < 0.8 and time.monotonic() - t0 < args.wait_s + 20:
        time.sleep(0.05)
    stop.set()
    sock.close()

    mt = [e for e in events if e.get("t") == "mt"]
    bad = [e for e in events if e.get("t") in ("empty", "error")]
    status = [e for e in events if e.get("t") == "status"]
    print(f"\n中继判出 {len(status)} 段" + (f"（首段 {status[0].get('frames')} 帧 "
          f"= {status[0].get('frames', 0) * 0.04:.2f}s，原句 {speech_s:.2f}s）" if status else ""))
    for e in mt:
        print(f"  ASR  {e.get('src')!r}")
        print(f"  译文 {e.get('dst')!r}")
        print(f"  耗时 asr={e.get('asr_ms')} mt={e.get('mt_ms')} tts={e.get('tts_ms')}")
    for e in bad:
        print(f"  {e.get('t')}: {e}")
    print(f"  下行音频 {len(down) / 2 / SR:.2f}s")

    report_downlink(bytes(down), arrivals)

    if not mt:
        print("\n判定：没有出结果")
        return 1
    keep = 1 - abs(status[0]["frames"] * 0.04 - speech_s) / speech_s if status else 0
    print(f"\n段完整度 {keep * 100:.0f}%（100%=整句都收进去了，明显偏低就是被切了）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
