# -*- coding: utf-8 -*-
"""在服务器本地验证 set_key / get_config 协议（密钥全程不出这台机）。

跑法（在 relay 目录）：
    MOSAICO_RELAY_TOKEN=... python3 probe_devconfig.py --port 8443
"""

import argparse
import json
import os
import socket
import struct
import sys
import time

MAGIC, VERSION = 0x4D, 1
T_EVENT = 0x10


def encode(payload, seq=0, ftype=T_EVENT):
    return struct.pack(">BBBBHH", MAGIC, VERSION, ftype, 0, len(payload), seq) + payload


def read_events(sock, want, timeout=25.0):
    """读到 want 里任一 t 出现就返回，返回 (dict, 全部事件列表)。"""
    buf = bytearray()
    seen = []
    end = time.monotonic() + timeout
    sock.settimeout(1.0)
    while time.monotonic() < end:
        try:
            chunk = sock.recv(4096)
            if not chunk:
                break
        except socket.timeout:
            continue
        buf.extend(chunk)
        while len(buf) >= 8:
            magic, ver, ftype, _fl, plen, _seq = struct.unpack_from(">BBBBHH", buf, 0)
            if magic != MAGIC or ver != VERSION:
                del buf[:1]
                continue
            if len(buf) < 8 + plen:
                break
            payload = bytes(buf[8:8 + plen])
            del buf[:8 + plen]
            if ftype != T_EVENT:
                continue
            try:
                ev = json.loads(payload.decode("utf-8"))
            except Exception:
                continue
            seen.append(ev)
            if ev.get("t") in want:
                return ev, seen
    return None, seen


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8443)
    args = ap.parse_args()

    tok = os.environ.get("MOSAICO_RELAY_TOKEN", "")
    s = socket.create_connection((args.host, args.port), timeout=10)
    s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

    s.sendall(encode(json.dumps({
        "t": "hello", "proto": 1, "fw": "probe-devconfig",
        "lang": ["zh", "en"], "caps": {"opus": False, "aec": False}, "tok": tok,
    }).encode()))
    ack, _ = read_events(s, {"hello_ack", "error"})
    if not ack or ack.get("t") != "hello_ack":
        print("HELLO_FAIL", ack)
        return 1
    print("hello_ack: feat =", ack.get("feat"), " pair =", ack.get("pair"),
          " pairs =", len(ack.get("pairs") or []))

    s.sendall(encode(json.dumps({"t": "get_config"}).encode()))
    cfg, _ = read_events(s, {"config", "error"})
    print("\n[1] get_config ->", json.dumps(cfg, ensure_ascii=False))
    ok1 = bool(cfg) and cfg.get("t") == "config" and "key" not in json.dumps(cfg).replace("key_masked", "").replace("key_set", "")
    print("    明文泄漏检查:", "PASS（无明文字段）" if ok1 else "🔴 FAIL")

    cur = ""
    try:
        d = json.load(open(os.path.expanduser("~/.mosaico/config.json")))
        cur = (d.get("mt") or {}).get("key") or ""
    except Exception as exc:
        print("读本地 config.json 失败:", exc)
    if not cur:
        print("\n没有现存 key，跳过后两项")
        s.close()
        return 0

    print("\n[2] set_key（写入**同一个**现存 key，幂等，验证写盘链路）")
    s.sendall(encode(json.dumps({"t": "set_key", "scope": "mt", "key": cur,
                                 "probe": True}).encode()))
    a2, _ = read_events(s, {"config_ack", "error"})
    print("    ->", json.dumps(a2, ensure_ascii=False))

    print("\n[3] set_key（故意给坏 key，必须被拒且**不写盘**）")
    s.sendall(encode(json.dumps({"t": "set_key", "scope": "mt",
                                 "key": "sk-0000000000000000000000000000dead",
                                 "probe": True}).encode()))
    a3, _ = read_events(s, {"config_ack", "error"})
    print("    ->", json.dumps(a3, ensure_ascii=False))

    s.sendall(encode(json.dumps({"t": "get_config"}).encode()))
    cfg2, _ = read_events(s, {"config", "error"})
    print("\n[4] 再读一次，确认仍是好 key:", json.dumps(cfg2, ensure_ascii=False).replace(
        '"path"', '"path"'))

    verdict = (bool(a2) and a2.get("ok") is True and bool(a3) and a3.get("ok") is False
               and cfg2 and cfg2.get("t") == "config")
    print("\nVERDICT:", "PASS" if verdict else "FAIL")
    s.close()
    return 0 if verdict else 1


if __name__ == "__main__":
    sys.exit(main())
