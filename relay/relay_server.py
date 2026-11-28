#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""ESP-Mosaico 中继。

按 docs/ARCHITECTURE.md §4 的帧协议 v1 收发。三种模式：

    interpret     一段话 → ASR → 机器翻译 → TTS → 回放译文（M1 正式形态）
    echo          逐帧原样回显，只用来量链路 RTT
    echo-segment  按句回放，听感接近真人对话，用来验半双工与下行播放

用法：
    python3 relay_server.py --host 0.0.0.0 --port 8780 --mode interpret
"""

from __future__ import annotations

import argparse
import json
import math
import queue
import socket
import struct
import threading
import time

MAGIC = 0x4D
VERSION = 1

TYPE_AUDIO_UP = 0x01
TYPE_AUDIO_DOWN_PCM = 0x02
TYPE_AUDIO_DOWN_STREAM = 0x03
TYPE_EVENT = 0x10
TYPE_METRICS = 0x11

FLAG_KEYFRAME = 0x01
FLAG_SEGMENT_START = 0x02
FLAG_SEGMENT_END = 0x04
FLAG_DROPPED = 0x08

HEADER = struct.Struct(">BBBBHH")  # magic, ver, type, flags, payload_len, seq
HEADER_BYTES = HEADER.size
MAX_PAYLOAD = 1400

TYPE_NAMES = {
    TYPE_AUDIO_UP: "AUDIO_UP",
    TYPE_AUDIO_DOWN_PCM: "AUDIO_DOWN_PCM",
    TYPE_AUDIO_DOWN_STREAM: "AUDIO_DOWN_STREAM",
    TYPE_EVENT: "EVENT",
    TYPE_METRICS: "METRICS",
}


def encode_frame(ftype: int, seq: int, payload: bytes = b"", flags: int = 0) -> bytes:
    """封一帧；载荷超长直接抛错，绝不静默截断。"""
    if len(payload) > MAX_PAYLOAD:
        raise ValueError(f"payload {len(payload)} > {MAX_PAYLOAD}")
    return HEADER.pack(MAGIC, VERSION, ftype, flags, len(payload), seq & 0xFFFF) + payload


class Stats:
    """每个连接一份计数，1 秒打一行。"""

    def __init__(self) -> None:
        self.frames_up = 0
        self.frames_down = 0
        self.bytes_up = 0
        self.bad_frames = 0
        self.segments = 0
        self.last_total_ms = 0.0
        self.started = time.monotonic()

    def snapshot(self) -> str:
        elapsed = max(time.monotonic() - self.started, 1e-6)
        tail = f" model={self.last_total_ms:.0f}ms" if self.last_total_ms else ""
        return (
            f"up={self.frames_up}帧 {self.bytes_up / elapsed / 1024:.0f}KB/s "
            f"down={self.frames_down}帧 seg={self.segments} bad={self.bad_frames}{tail}"
        )


def frame_rms(payload: bytes) -> float:
    """PCM s16le 单声道均方根；只用来看有没有人说话，不做音质判断。"""
    if len(payload) < 2:
        return 0.0
    samples = struct.unpack(f"<{len(payload) // 2}h", payload[: len(payload) // 2 * 2])
    return (sum(s * s for s in samples) / len(samples)) ** 0.5


class Session(threading.Thread):
    """一条设备连接：解析帧 → 交 handle_frame() → 结果写回。

    发送统一走 out_q + 发送线程：按句回放要按 40 ms 节拍吐，不能让 recv 循环陪着等。
    """

    def __init__(self, conn: socket.socket, addr: tuple, opts: argparse.Namespace) -> None:
        super().__init__(daemon=True)
        self.conn = conn
        self.addr = addr
        self.mode = opts.mode
        self.src_lang = getattr(opts, "src_lang", "zh")
        self.dst_lang = getattr(opts, "dst_lang", "en")
        self.echo_delay_s = opts.echo_delay_ms / 1000.0
        self.pace_s = opts.pace_ms / 1000.0
        self.silence_rms = opts.silence_rms
        self.silence_frames = opts.silence_frames
        self.max_segment_frames = opts.max_segment_frames
        self.startup_tone_ms = getattr(opts, "startup_tone_ms", 0)
        self.idle_timeout_s = getattr(opts, "idle_timeout_s", 15.0)
        # 自测字幕：不经过 ASR/MT，直接往设备推一句定稿，用来单测屏幕渲染
        demo = getattr(opts, "demo_subtitle", "") or ""
        self.demo = tuple(demo.split("|", 1)) if "|" in demo else None
        self.demo_last = 0.0
        self.stats = Stats()
        self.running = True
        self.hello_done = False
        self.session_id = f"{int(time.time()) & 0xFFFF:04x}"
        self.out_q: queue.Queue = queue.Queue(maxsize=512)
        self.segment: list[tuple[int, int, bytes]] = []
        self.silent_run = 0
        # interpret 模式：段落排队交给后台线程，绝不阻塞 recv 循环
        self.interp = None
        self.seg_q: queue.Queue = queue.Queue(maxsize=3)
        if self.mode == "interpret":
            # 延迟导入：echo 模式在没装 av/piper 的机器上也要能跑起来
            from relay_pipeline import Interpreter

            self.interp = Interpreter(opts.src_lang, opts.dst_lang)

    # ---- 帧发送 -------------------------------------------------------
    def _send_now(self, ftype: int, seq: int, payload: bytes = b"", flags: int = 0) -> None:
        try:
            self.conn.sendall(encode_frame(ftype, seq, payload, flags))
            if ftype in (TYPE_AUDIO_DOWN_PCM, TYPE_AUDIO_DOWN_STREAM):
                self.stats.frames_down += 1
        except OSError as exc:
            print(f"[{self.addr[0]}:{self.addr[1]}] send failed: {exc}", flush=True)
            self.running = False

    def send_frame(self, ftype: int, seq: int, payload: bytes = b"", flags: int = 0) -> None:
        try:
            self.out_q.put_nowait((ftype, seq, payload, flags))
        except queue.Full:
            print("out queue full, dropping downlink frame", flush=True)

    def send_event(self, obj: dict) -> None:
        self.send_frame(TYPE_EVENT, 0, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def sender_loop(self) -> None:
        while self.running:
            try:
                ftype, seq, payload, flags = self.out_q.get(timeout=0.2)
            except queue.Empty:
                continue
            if ftype in (TYPE_AUDIO_DOWN_PCM, TYPE_AUDIO_DOWN_STREAM) and self.pace_s:
                time.sleep(self.pace_s)  # 按帧长节拍，避免一次灌爆设备播放队列
            self._send_now(ftype, seq, payload, flags)

    # ---- 业务回调（换 ASR/MT/TTS 时只改这里）---------------------------
    def handle_audio(self, seq: int, flags: int, payload: bytes) -> None:
        if self.mode == "echo":
            if self.echo_delay_s:
                time.sleep(self.echo_delay_s)
            self.send_frame(TYPE_AUDIO_DOWN_PCM, seq, payload, flags)
            return
        if self.mode == "silent":
            return

        # echo-segment 与 interpret 共用同一套断句逻辑，区别只在 flush 之后干什么
        self.segment.append((seq, flags, payload))
        if frame_rms(payload) < self.silence_rms:
            self.silent_run += 1
        else:
            self.silent_run = 0
        if self.silent_run >= self.silence_frames or len(self.segment) >= self.max_segment_frames:
            self.flush_segment()

    def flush_segment(self) -> None:
        if len(self.segment) <= self.silence_frames:
            self.segment.clear()  # 只有静音，不值得送去识别
            self.silent_run = 0
            return
        self.stats.segments += 1
        seg_id = self.stats.segments
        # 去掉尾部静音：ASR 少算一点就快一点，而且尾静音容易引出幻觉词
        keep = max(1, len(self.segment) - self.silent_run)
        frames = self.segment[:keep]
        self.segment.clear()
        self.silent_run = 0

        print(
            f"[{self.addr[0]}:{self.addr[1]}] segment #{seg_id}: {len(frames)}帧 "
            f"{len(frames) * 0.04:.2f}s",
            flush=True,
        )
        self.send_event({"t": "status", "seg": seg_id, "frames": len(frames)})
        if self.interp:
            self.submit_segment(seg_id, b"".join(p for _, _, p in frames))
            return
        for seq, flags, payload in frames:
            self.send_frame(TYPE_AUDIO_DOWN_PCM, seq, payload, flags)

    def submit_segment(self, seg_id: int, pcm: bytes) -> None:
        """段落入队。满了丢最旧的：宁可漏一句，也不能让排队越拖越长。"""
        try:
            self.seg_q.put_nowait((seg_id, pcm))
        except queue.Full:
            try:
                dropped = self.seg_q.get_nowait()
                print(f"interpret queue full, dropping segment #{dropped[0]}", flush=True)
            except queue.Empty:
                pass
            try:
                self.seg_q.put_nowait((seg_id, pcm))
            except queue.Full:
                print(f"interpret queue full, dropping segment #{seg_id}", flush=True)

    def worker_loop(self) -> None:
        """串行跑 ASR→MT→TTS。串行是必须的：设备半双工，一次只能说一句。"""
        while self.running:
            try:
                seg_id, pcm = self.seg_q.get(timeout=0.2)
            except queue.Empty:
                continue
            t0 = time.monotonic()
            try:
                res = self.interp.run(pcm)
            except Exception as exc:  # 一次失败不许拖垮会话
                print(f"[{self.addr[0]}:{self.addr[1]}] segment #{seg_id} "
                      f"interpret failed: {exc!r}", flush=True)
                self.send_event({"t": "error", "code": "pipeline", "seg": seg_id})
                continue
            if not res:
                self.send_event({"t": "empty", "seg": seg_id})
                continue

            # 文本事件先入队，字幕要先于声音出现。
            # 120 字符是屏上「一行原文 + 两行译文」的容量上限；多发的部分设备也显示不了，
            # 反而可能把事件帧撑过设备的 1 KB 缓冲。
            self.send_event({
                "t": "mt",
                "seg": seg_id,
                "src": res["src_text"][:120],
                "dst": res["dst_text"][:120],
                "from": res["src_lang"],
                "to": res["dst_lang"],
                "asr_ms": round(res["asr_ms"]),
                "mt_ms": round(res["mt_ms"]),
                "tts_ms": round(res["tts_ms"]),
            })
            for i, frame in enumerate(res["frames"]):
                self.send_frame(TYPE_AUDIO_DOWN_PCM, i & 0xFFFF, frame)

            print(
                f"[{self.addr[0]}:{self.addr[1]}] seg #{seg_id} "
                f"{res['src_text'][:40]!r} -> {res['dst_text'][:40]!r} "
                f"asr={res['asr_ms']:.0f} mt={res['mt_ms']:.0f} "
                f"tts={res['tts_ms']:.0f} total={res['total_ms']:.0f} ms "
                f"audio={res['audio_s']:.2f}s",
                flush=True,
            )
            self.stats.last_total_ms = res["total_ms"]

    def handle_event(self, payload: bytes) -> None:
        try:
            obj = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self.stats.bad_frames += 1
            print(f"bad event json: {exc}", flush=True)
            return
        kind = obj.get("t")
        if kind == "hello":
            self.hello_done = True
            print(
                f"[{self.addr[0]}:{self.addr[1]}] hello: fw={obj.get('fw')} "
                f"lang={obj.get('lang')} caps={obj.get('caps')}",
                flush=True,
            )
            self.send_event(
                {
                    "t": "hello_ack",
                    "proto": VERSION,
                    "session": self.session_id,
                    "down": {"codec": "pcm", "sr": 16000},
                    "lang": {"from": self.src_lang, "to": self.dst_lang},
                }
            )
        else:
            print(f"event {kind}: {json.dumps(obj, ensure_ascii=False)[:160]}", flush=True)

    def handle_metrics(self, payload: bytes) -> None:
        try:
            obj = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return
        print(f"metrics: {json.dumps(obj, ensure_ascii=False)[:160]}", flush=True)

    # ---- 下行自测音 ---------------------------------------------------
    def emit_startup_tone(self, total_ms: int) -> None:
        """连上就播一段 440 Hz。

        没有人在场说话时，回显模式一段都不会触发，下行链路就永远验证不到。
        这个音是确定性的：设备喇叭响了，就证明 中继→设备→喇叭 整条通了。
        """
        if total_ms <= 0:
            return
        rate, freq, amp, fade = 16000, 440.0, 6000, 240
        total = rate * total_ms // 1000
        frame = 640  # 40 ms @16 kHz
        pcm = bytearray()
        for n in range(total):
            if n < fade:
                env = n / fade
            elif n > total - fade:
                env = max(0.0, (total - n) / fade)
            else:
                env = 1.0
            pcm.extend(struct.pack("<h", int(amp * env * math.sin(2 * math.pi * freq * n / rate))))
        step = frame * 2
        for i in range(0, len(pcm), step):
            self.send_frame(TYPE_AUDIO_DOWN_PCM, 0, bytes(pcm[i : i + step]))
        print(f"[{self.addr[0]}:{self.addr[1]}] startup tone {total_ms} ms queued", flush=True)

    # ---- 主循环 -------------------------------------------------------
    def run(self) -> None:
        buf = bytearray()
        last_report = time.monotonic()
        last_rx = time.monotonic()
        threading.Thread(target=self.sender_loop, daemon=True).start()
        self.emit_startup_tone(self.startup_tone_ms)
        if self.interp:
            threading.Thread(target=self.worker_loop, daemon=True).start()
        self.conn.settimeout(0.5)
        while self.running:
            try:
                chunk = self.conn.recv(4096)
                if not chunk:
                    print(f"[{self.addr}] peer closed the connection", flush=True)
                    break  # 对端正常关闭：必须跳出，否则空转
            except socket.timeout:
                chunk = b""
            except OSError as exc:
                print(f"[{self.addr}] recv failed: {exc}", flush=True)
                break
            if chunk:
                buf.extend(chunk)
                last_rx = time.monotonic()

            # 半包/粘包处理：凑够一帧才消费
            while len(buf) >= HEADER_BYTES:
                magic, ver, ftype, flags, plen, seq = HEADER.unpack_from(buf, 0)
                if magic != MAGIC or ver != VERSION or plen > MAX_PAYLOAD:
                    self.stats.bad_frames += 1
                    resync = buf.find(bytes([MAGIC]), 1)
                    if resync < 0:
                        buf.clear()
                    else:
                        del buf[:resync]
                    continue
                if len(buf) < HEADER_BYTES + plen:
                    break
                payload = bytes(buf[HEADER_BYTES : HEADER_BYTES + plen])
                del buf[: HEADER_BYTES + plen]

                if ftype == TYPE_AUDIO_UP:
                    self.stats.frames_up += 1
                    self.stats.bytes_up += plen
                    self.handle_audio(seq, flags, payload)
                elif ftype == TYPE_EVENT:
                    self.handle_event(payload)
                elif ftype == TYPE_METRICS:
                    self.handle_metrics(payload)
                else:
                    print(f"unknown type 0x{ftype:02x} len={plen}", flush=True)

            now = time.monotonic()
            # 自测字幕：每 5 秒重发一次，保证截图总能抓到（设备侧 8 s 无更新会清屏）
            if self.demo and now - self.demo_last >= 5.0:
                self.demo_last = now
                self.send_event({
                    "t": "mt", "seg": 0,
                    "src": self.demo[0], "dst": self.demo[1],
                    "from": self.src_lang, "to": self.dst_lang,
                    "asr_ms": 0, "mt_ms": 0, "tts_ms": 0,
                })
            # 设备重启时不会发 FIN，半开连接会一直挂着（实测漏出一个僵尸会话）。
            # 上行是 25 帧/s，静默超过 idle_timeout 一定是死了。
            if now - last_rx > self.idle_timeout_s:
                print(
                    f"[{self.addr[0]}:{self.addr[1]}] idle {now - last_rx:.1f}s, closing stale session",
                    flush=True,
                )
                break
            if now - last_report >= 1.0:
                last_report = now
                print(f"[{self.addr[0]}:{self.addr[1]}] {self.stats.snapshot()}", flush=True)

            if not chunk:
                time.sleep(0.01)

        self.running = False
        try:
            self.conn.close()
        except OSError:
            pass
        print(f"[{self.addr[0]}:{self.addr[1]}] session closed", flush=True)


def main() -> None:
    ap = argparse.ArgumentParser(description="ESP-Mosaico relay (frame protocol v1)")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8780)
    ap.add_argument(
        "--mode",
        choices=["interpret", "echo", "echo-segment", "silent"],
        default="interpret",
        help="interpret=翻译（默认）；echo=逐帧回显只测链路；echo-segment=按句回放",
    )
    ap.add_argument("--src-lang", default="zh", help="源语言（auto=交给 ASR 判断）")
    ap.add_argument("--dst-lang", default="en", help="目标语言")
    ap.add_argument("--echo-delay-ms", type=int, default=0, help="逐帧回显时人为加延迟")
    ap.add_argument("--pace-ms", type=int, default=40, help="下行每帧节拍，40=16k/40ms 实时")
    ap.add_argument("--silence-rms", type=float, default=300.0, help="判静音的能量阈值")
    ap.add_argument("--silence-frames", type=int, default=8,
                    help="连续多少静音帧算一句结束（8=320 ms，越小越快但容易切断停顿）")
    ap.add_argument("--max-segment-frames", type=int, default=75,
                    help="一句最长多少帧（75=3 s）。正常靠静音断句，这只是兜底上限")
    ap.add_argument(
        "--startup-tone-ms",
        type=int,
        default=0,
        help="连上后播一段 440 Hz 自测音（毫秒，0=关闭），用来验证下行播放通路",
    )
    ap.add_argument(
        "--idle-timeout-s",
        type=float,
        default=15.0,
        help="多久收不到任何字节就判为僵尸会话（设备重启不发 FIN）",
    )
    ap.add_argument(
        "--demo-subtitle",
        default="",
        metavar="ZH|EN",
        help="每 5 秒给设备发一条假字幕（格式：原文|译文），用来验证屏幕渲染而不必真说话",
    )
    args = ap.parse_args()

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((args.host, args.port))
    srv.listen(4)
    print(f"relay listening on {args.host}:{args.port} mode={args.mode}", flush=True)

    try:
        while True:
            conn, addr = srv.accept()
            print(f"connect from {addr[0]}:{addr[1]}", flush=True)
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            try:
                Session(conn, addr, args).start()
            except Exception as exc:  # 单个会话出错不许拖垮整个服务
                print(f"[{addr[0]}:{addr[1]}] session setup failed: {exc!r}", flush=True)
                try:
                    conn.close()
                except OSError:
                    pass
    except KeyboardInterrupt:
        print("relay stopped", flush=True)
    finally:
        srv.close()


if __name__ == "__main__":
    main()
