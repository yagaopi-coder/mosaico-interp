#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""语言对端到端验收：合成一段话 -> 当设备灌给中继 -> 看译文和方向对不对。

用法（在 168 上跑，需要 edge-tts / av）：
    .venv/bin/python test_pairs.py                 # 跑全部三对
    .venv/bin/python test_pairs.py --pair zh:ja    # 只跑一对
    .venv/bin/python test_pairs.py --port 8780

为什么不直接用现成的 wav：加语言之后要验的是"每一对的两个方向"，音频得跟着
语言变，所以现场合成。合成走 edge，跟中继 TTS 同一个源，音色差异不会干扰判定。
"""

import argparse
import json
import socket
import struct
import sys
import threading
import time

import av
import edge_tts

MAGIC, VER = 0x4D, 1
FRAME_BYTES = 1280  # 40 ms @ 16 kHz 单声道 s16
TYPE_AUDIO_UP, TYPE_EVENT = 0x01, 0x10

# 每一对语言要各说一句，用来验双向。中文那句特意带车间术语。
SENTENCES = {
    "zh": ("zh-CN-XiaoxiaoNeural", "这个零件的螺纹孔超差了，需要返工，交期是下周五。"),
    "en": ("en-US-AriaNeural", "The thread hole is out of tolerance, we need to rework it."),
    "ja": ("ja-JP-NanamiNeural", "この図面の公差を確認してください。納期は来週の金曜日です。"),
    "yue": ("zh-HK-HiuMaanNeural", "呢個零件嘅螺紋孔超差咗，要返工，交期係下個禮拜五。"),
}

PLAN = {
    "zh:en": ["zh", "en"],
    "zh:ja": ["zh", "ja"],
    # 普/粤是两条**单向**：各自只测自己那个方向。原先写成 {"zh:yue": ["yue"]}
    # 是错的——那条语言对现在代表"说普通话、译成粤语"，灌粤语音频必然判错方向。
    "zh:yue": ["zh"],
    "yue:zh": ["yue"],
}


def encode(ftype, seq, payload=b"", flags=0):
    return struct.pack(">BBBBHH", MAGIC, VER, ftype, flags, len(payload), seq & 0xFFFF) + payload


def synth_pcm(lang):
    voice, text = SENTENCES[lang]

    async def run():
        buf = bytearray()
        async for chunk in edge_tts.Communicate(text, voice).stream():
            if chunk["type"] == "audio":
                buf.extend(chunk["data"])
        return bytes(buf)

    import asyncio

    mp3 = asyncio.run(run())
    codec = av.CodecContext.create("mp3", "r")
    rs = av.AudioResampler(format="s16", layout="mono", rate=16000)
    out = bytearray()
    for packet in codec.parse(mp3):
        for frame in codec.decode(packet):
            for rframe in rs.resample(frame):
                need = rframe.samples * rframe.layout.nb_channels * 2
                out.extend(bytes(rframe.planes[0])[:need])
    for rframe in rs.resample(None):
        need = rframe.samples * rframe.layout.nb_channels * 2
        out.extend(bytes(rframe.planes[0])[:need])
    return text, bytes(out)


class Client:
    def __init__(self, port):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=10)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.events = []
        self.down_bytes = 0
        self._seq = 0  # 上行帧序号，跨句连续（中继按序号不管，但保持真实）
        self._stop = threading.Event()
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self):
        buf = bytearray()
        self.sock.settimeout(0.5)
        while not self._stop.is_set():
            try:
                chunk = self.sock.recv(8192)
            except socket.timeout:
                continue
            except OSError:
                break
            if not chunk:
                break
            buf.extend(chunk)
            while len(buf) >= 8:
                magic, ver, ftype, flags, plen, seq = struct.unpack_from(">BBBBHH", buf, 0)
                if magic != MAGIC or ver != VER:
                    del buf[:1]
                    continue
                if len(buf) < 8 + plen:
                    break
                payload = bytes(buf[8:8 + plen])
                del buf[:8 + plen]
                if ftype == TYPE_EVENT:
                    try:
                        self.events.append(json.loads(payload.decode("utf-8")))
                    except Exception:
                        pass
                elif ftype == 0x02:
                    self.down_bytes += len(payload)

    def hello(self):
        self.sock.sendall(encode(TYPE_EVENT, 0, json.dumps({
            "t": "hello", "proto": 1, "fw": "test_pairs",
            "lang": ["zh", "en", "ja", "yue"],
            "caps": {"opus": False, "aec": False},
        }).encode()))
        time.sleep(0.3)

    def set_pair(self, pair):
        self.sock.sendall(encode(TYPE_EVENT, 0, json.dumps({"t": "set_pair", "pair": pair}).encode()))
        time.sleep(0.3)

    def speak(self, pcm, keep_s=10.0):
        frames = [pcm[i:i + FRAME_BYTES] for i in range(0, len(pcm), FRAME_BYTES)]
        for frame in frames:
            self._send_audio(frame)
            time.sleep(0.04)
        # 静音尾巴要盖过中继的 --silence-frames（现役 25 帧=1 s），否则不断句
        for _ in range(30):
            self._send_audio(b"\x00" * FRAME_BYTES)
            time.sleep(0.04)
        # 必须等**播报真的放完**再发下一句，否则下一句的开头会被播报闸门吃掉。
        # 一开始这里写死 sleep(10)，日语那顿播报 9.24 s，正好卡在边界上，
        # 结果下一句的前 1.24 s 被丢、只剩半截送去识别，whisper 编出
        # 「ご視聴ありがとうございました」。改成看下行是否真的安静了。
        self.wait_downlink_idle(keep_s)

    def _send_audio(self, frame):
        self.sock.sendall(encode(TYPE_AUDIO_UP, self._seq, frame))
        self._seq += 1

    def wait_downlink_idle(self, min_wait=1.0, quiet_s=2.5, max_wait=25.0):
        """等下行不再来帧，期间照常推静音——真机就是这样。

        🔴 等待时**不能**一声不吭：中继的 --idle-timeout-s 是 15 s，收不到任何
        字节就判僵尸会话直接关连接，下一句发上去就是 BrokenPipe。
        """
        began = time.monotonic()
        last = self.down_bytes
        last_change = time.monotonic()
        next_check = began
        while time.monotonic() - began < max_wait:
            self._send_audio(b"\x00" * FRAME_BYTES)
            time.sleep(0.04)
            now = time.monotonic()
            if now < next_check:
                continue
            next_check = now + 0.2
            if self.down_bytes != last:
                last = self.down_bytes
                last_change = now
            if now - began >= min_wait and now - last_change >= quiet_s:
                return

    def reset(self):
        self.events.clear()
        self.down_bytes = 0

    def close(self):
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8780)
    ap.add_argument("--pair", default="")
    args = ap.parse_args()

    c = Client(args.port)
    c.hello()
    ack = next((e for e in c.events if e.get("t") == "hello_ack"), None)
    if not ack:
        print("FAIL: 没有 hello_ack")
        return 1
    print("hello_ack pairs:", ack.get("pairs"), " current:", ack.get("pair"))

    plans = {args.pair: PLAN[args.pair]} if args.pair else PLAN
    pcm_cache = {}
    fails = 0
    for pair, langs in plans.items():
        print("=" * 18, pair)
        c.reset()
        c.set_pair(pair)
        ack = next((e for e in c.events if e.get("t") == "pair_ack"), None)
        print("  pair_ack:", ack.get("pair") if ack else "MISSING")
        if not ack:
            fails += 1
            continue
        for lang in langs:
            if lang not in pcm_cache:
                pcm_cache[lang] = synth_pcm(lang)
            text, pcm = pcm_cache[lang]
            c.reset()
            c.speak(pcm)
            mt = next((e for e in c.events if e.get("t") == "mt"), None)
            empty = next((e for e in c.events if e.get("t") == "empty"), None)
            if not mt:
                why = empty and "empty(护栏挡了)" or "无事件"
                print(f"  [{lang}] FAIL {why}  原句 {text}")
                fails += 1
                continue
            ok = mt.get("to") != mt.get("from")
            fails += 0 if ok else 1
            print(f"  [{lang}] {'OK ' if ok else 'BAD'} {mt.get('from')}->{mt.get('to')} "
                  f"下行 {c.down_bytes / 32000:.2f}s")
            print(f"        原话 {mt.get('src', '')}")
            print(f"        译文 {mt.get('dst', '')}")
    c.close()
    print("=" * 18, "总计", "PASS" if not fails else f"{fails} 项失败")
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
