#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""中继自测客户端：不接设备也能验证帧协议、回显与 RTT。

用法：
    python3 relay_selftest.py relay.example.com 8780 --frames 50
"""

from __future__ import annotations

import argparse
import json
import socket
import struct
import time

MAGIC = 0x4D
VERSION = 1
TYPE_AUDIO_UP = 0x01
TYPE_AUDIO_DOWN_PCM = 0x02
TYPE_EVENT = 0x10
HEADER = struct.Struct(">BBBBHH")
HEADER_BYTES = HEADER.size
PAYLOAD = 1280  # 16 kHz/16 bit/单声道 40 ms


def encode(ftype: int, seq: int, payload: bytes = b"", flags: int = 0) -> bytes:
    return HEADER.pack(MAGIC, VERSION, ftype, flags, len(payload), seq & 0xFFFF) + payload


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("host")
    ap.add_argument("port", type=int)
    ap.add_argument("--frames", type=int, default=50)
    ap.add_argument("--interval-ms", type=float, default=40.0)
    args = ap.parse_args()

    sock = socket.create_connection((args.host, args.port), timeout=5)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    sock.settimeout(3)

    hello = json.dumps(
        {"t": "hello", "proto": 1, "fw": "selftest", "lang": ["zh", "en"], "caps": {"opus": False}}
    ).encode()
    sock.sendall(encode(TYPE_EVENT, 0, hello))

    sent_at: dict[int, float] = {}
    rtts: list[float] = []
    echoes = 0
    bad = 0
    buf = bytearray()

    def pump(wait_s: float) -> None:
        nonlocal echoes, bad
        sock.settimeout(wait_s)
        try:
            buf.extend(sock.recv(4096))
        except socket.timeout:
            return
        while len(buf) >= HEADER_BYTES:
            magic, ver, ftype, flags, plen, seq = HEADER.unpack_from(buf, 0)
            if magic != MAGIC or ver != VERSION or plen > 1400:
                bad += 1
                del buf[0]
                continue
            if len(buf) < HEADER_BYTES + plen:
                return
            payload = bytes(buf[HEADER_BYTES : HEADER_BYTES + plen])
            del buf[: HEADER_BYTES + plen]
            if ftype == TYPE_AUDIO_DOWN_PCM:
                echoes += 1
                if seq in sent_at:
                    rtts.append((time.perf_counter() - sent_at.pop(seq)) * 1000)
            elif ftype == TYPE_EVENT:
                print("event:", json.loads(payload.decode()))

    pump(1.0)  # 等 hello_ack

    for i in range(args.frames):
        seq = i & 0xFFFF
        payload = bytes([seq & 0xFF]) * PAYLOAD
        sent_at[seq] = time.perf_counter()
        sock.sendall(encode(TYPE_AUDIO_UP, seq, payload))
        time.sleep(args.interval_ms / 1000.0)
        pump(0.002)

    deadline = time.time() + 2.0
    while time.time() < deadline and len(rtts) < args.frames:
        pump(0.1)

    print(f"echoes={echoes}/{args.frames} bad={bad}")
    if rtts:
        rtts.sort()
        print(
            f"RTT ms  min={rtts[0]:.1f} p50={rtts[len(rtts) // 2]:.1f} "
            f"max={rtts[-1]:.1f} avg={sum(rtts) / len(rtts):.1f}"
        )
    sock.close()


if __name__ == "__main__":
    main()
