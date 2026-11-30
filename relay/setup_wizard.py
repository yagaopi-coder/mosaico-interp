#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""首次运行向导：选翻译模型、选语音识别来源。

为什么要有这个：中继原来靠环境变量和手写的 `relay/mt_secret.local` 配密钥，
这是给做这个项目的人用的，不是给拿到固件的人用的。装上之后第一件事应该是
"填个 key 就能跑"，而不是"去读 README 找 export 语句"。

语音识别单独一节，因为"必须自己装 faster-whisper 跑一个模型"恰恰是这套东西
最难上手的部分。能给的选择：
    本地模型   离线，但要自己跑 asr_server.py
    DeepSeek   和翻译同一个 key，¥0.39/小时
    Groq       whisper-large-v3-turbo，有免费额度
    其他       任何 OpenAI 兼容的 /audio/transcriptions

三种呈现方式，按可用性从好到差退：
   1. Tk 图形对话框（有 tkinter 且有显示）
   2. 控制台逐项问答（stdin 是终端）
   3. 什么都不做，返回 None —— 调用方打印一句提示，按默认值继续跑

第 3 种是给无人值守启动留的：定时任务、systemd、ssh 里跑脚本都不该被弹窗卡住。
"""

from __future__ import annotations

import getpass
import io
import json
import struct
import sys
import threading
import time
import urllib.error
import urllib.request
import wave

import appconfig


def _base_of(url: str) -> str:
    """把 …/v1/chat/completions 或 …/asr 削成 host:port 那一截，用来测连通性。"""
    text = url.strip().rstrip("/")
    for tail in ("/v1/chat/completions", "/chat/completions", "/audio/transcriptions",
                 "/v1/tools/asr", "/asr", "/health"):
        if text.endswith(tail):
            return text[: -len(tail)]
    return text


def _http(url: str, body: dict | None = None, key: str = "", timeout: float = 6.0):
    """最朴素的 JSON HTTP 调用。向导要能在只装了基础包的机器上跑，不引 httpx。"""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method="POST" if data else "GET")
    if data:
        req.add_header("Content-Type", "application/json")
    if key:
        req.add_header("Authorization", "Bearer " + key)
    started = time.time()
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = resp.read(4096).decode("utf-8", "replace")
        return resp.status, payload, time.time() - started


def _silence_wav(seconds: float = 1.0, rate: int = 16000) -> bytes:
    """一段静音，用来验云端 ASR 的鉴权和格式。

    真发一段人声才能验准确率，但向导阶段没有麦克风；静音只花 1 秒的计费
    （DeepSeek 折后不到一厘钱），却能把"key 错""格式不收"这两类问题当场暴露。
    """
    buf = io.BytesIO()
    with wave.open(buf, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(struct.pack("<h", 0) * int(rate * seconds))
    return buf.getvalue()


def _multipart(fields, filename: str, payload: bytes) -> tuple[bytes, str]:
    boundary = "----mosaicosetup"
    body = b""
    for name, value in fields:
        body += (f'--{boundary}\r\nContent-Disposition: form-data; '
                 f'name="{name}"\r\n\r\n{value}\r\n').encode()
    body += (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
             f'filename="{filename}"\r\nContent-Type: audio/wav\r\n\r\n').encode()
    body += payload + f"\r\n--{boundary}--\r\n".encode()
    return body, f"multipart/form-data; boundary={boundary}"


def test_mt(cfg: dict) -> tuple[bool, str]:
    """发一次 1 token 的对话请求，确认端点、模型名、密钥三者都对。"""
    mt = cfg["mt"]
    body = {
        "model": mt["model"],
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 1,
        "stream": False,
    }
    try:
        status, payload, cost = _http(mt["url"], body, mt["key"])
    except urllib.error.HTTPError as exc:
        detail = exc.read(300).decode("utf-8", "replace").strip()
        if exc.code in (401, 403):
            return False, f"鉴权失败（HTTP {exc.code}）：API key 不对或没权限"
        if exc.code == 404:
            return False, "地址不对（HTTP 404）：确认结尾是 /v1/chat/completions"
        if exc.code == 400:
            return False, f"请求被拒（HTTP 400）：多半是模型名不对 - {detail[:100]}"
        return False, f"HTTP {exc.code}：{detail[:120]}"
    except urllib.error.URLError as exc:
        return False, f"连不上：{exc.reason}"
    except Exception as exc:  # 超时、DNS、TLS 证书……
        return False, f"{type(exc).__name__}: {exc}"
    if status != 200:
        return False, f"HTTP {status}：{payload[:120]}"
    try:
        choices = json.loads(payload).get("choices")
    except ValueError:
        choices = None
    if not choices:
        return False, "端点返回了 200，但不是 OpenAI 格式（没有 choices）"
    return True, f"正常，{cost * 1000:.0f} ms"


def test_asr(cfg: dict) -> tuple[bool, str]:
    """本地问 /health；云端真发一段 1 s 静音过去验鉴权与格式。"""
    asr = cfg["asr"]
    provider = asr["provider"]
    if provider == "local":
        base = _base_of(asr["url"])
        try:
            status, _payload, cost = _http(base + "/health", timeout=4.0)
            if status == 200:
                return True, f"正常，{cost * 1000:.0f} ms"
        except Exception:
            pass
        host, _, port = base.split("//")[-1].partition(":")
        try:
            import socket
            sock = socket.create_connection((host or "127.0.0.1", int(port or 80)), timeout=3)
            sock.close()
        except Exception as exc:
            return False, f"连不上：{exc}"
        return True, "端口通了（服务没有 /health，无法确认模型已加载）"

    fields = []
    if provider == "openai":
        if asr["model"]:
            fields.append(("model", asr["model"]))
        fields.append(("response_format", "json"))
    body, content_type = _multipart(fields, "ping.wav", _silence_wav())
    req = urllib.request.Request(asr["url"], data=body, method="POST")
    req.add_header("Content-Type", content_type)
    if asr["key"]:
        req.add_header("Authorization", "Bearer " + asr["key"])
    started = time.time()
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            payload = resp.read(2048).decode("utf-8", "replace")
            status = resp.status
    except urllib.error.HTTPError as exc:
        detail = exc.read(300).decode("utf-8", "replace").strip()
        if exc.code in (401, 403):
            return False, f"鉴权失败（HTTP {exc.code}）：key 不对或没权限"
        if exc.code == 404:
            return False, "地址不对（HTTP 404）：确认是 /v1/tools/asr 或 /audio/transcriptions"
        return False, f"HTTP {exc.code}：{detail[:120]}"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"
    if status != 200:
        return False, f"HTTP {status}：{payload[:120]}"
    if "text" not in payload:
        return False, f"返回里没有 text 字段：{payload[:120]}"
    return True, f"正常，静音段识别返回空，{(time.time() - started) * 1000:.0f} ms"


def can_gui() -> bool:
    try:
        import tkinter
    except Exception:
        return False
    try:
        root = tkinter.Tk()
    except Exception:          # 没有 DISPLAY / 远程会话
        return False
    root.destroy()
    return True


def can_console() -> bool:
    try:
        return sys.stdin is not None and sys.stdin.isatty()
    except Exception:
        return False


def run(current: dict | None = None) -> dict | None:
    """弹出向导。用户取消返回 None；没有任何交互手段也返回 None。"""
    cfg = appconfig.merged(current)
    if can_gui():
        return _run_gui(cfg)
    if can_console():
        return _run_console(cfg)
    return None


def _asr_preset_of(cfg: dict) -> str:
    """从已有配置反推它对应哪个预设，好让对话框打开时停在正确的那一档。"""
    asr = cfg["asr"]
    if asr["provider"] == "local":
        return "local"
    if asr["provider"] == "deepseek":
        return "deepseek"
    if "groq" in asr["url"]:
        return "groq"
    return "openai"


# --------------------------------------------------------------- 图形对话框

def _run_gui(cfg: dict) -> dict | None:
    import tkinter as tk
    from tkinter import messagebox, ttk

    mt = cfg["mt"]
    state = {"result": None, "busy": False}

    root = tk.Tk()
    root.title("随声译 · 首次运行设置")
    root.resizable(False, False)
    try:                        # Windows 上让字体不那么糊
        root.tk.call("tk", "scaling", 1.25)
    except Exception:
        pass

    frm = ttk.Frame(root, padding=16)
    frm.grid(row=0, column=0, sticky="nsew")
    frm.columnconfigure(1, weight=1)
    frm.columnconfigure(2, weight=1)

    # ---- 翻译 ----
    ttk.Label(frm, text="翻译用哪个模型？", font=("", 11, "bold")).grid(
        row=0, column=0, columnspan=3, sticky="w")
    mode = tk.StringVar(value=mt["mode"])
    ttk.Radiobutton(frm, text="本地 / 自建 OpenAI 兼容端点", variable=mode,
                    value=appconfig.MODE_LOCAL).grid(row=1, column=0, columnspan=3, sticky="w")
    ttk.Radiobutton(frm, text="DeepSeek 官方 API", variable=mode,
                    value=appconfig.MODE_OFFICIAL).grid(row=2, column=0, columnspan=3, sticky="w")

    def field(row: int, label: str, value: str, show: str | None = None):
        ttk.Label(frm, text=label).grid(row=row, column=0, sticky="e", padx=(0, 8), pady=3)
        var = tk.StringVar(value=value)
        entry = ttk.Entry(frm, textvariable=var, width=52, show=show or "")
        entry.grid(row=row, column=1, columnspan=2, sticky="we", pady=3)
        return var, entry

    url_var, url_entry = field(3, "端点地址", mt["url"])
    model_var, _model_entry = field(4, "模型名", mt["model"])
    key_var, key_entry = field(5, "API Key", mt["key"], show="•")

    ttk.Separator(frm, orient="horizontal").grid(
        row=6, column=0, columnspan=3, sticky="we", pady=(10, 8))

    # ---- 语音识别 ----
    ttk.Label(frm, text="语音识别用哪个？", font=("", 11, "bold")).grid(
        row=7, column=0, columnspan=3, sticky="w")
    asr_key = tk.StringVar(value=_asr_preset_of(cfg))
    asr_radios = {}
    # 单列整行。四个选项的文案都很长，两列排会挤在标签列里被截断
    # （标签列只有"端点地址"那么宽）。顺序由 appconfig.ASR_ORDER 定，
    # DeepSeek 排第一（默认值也指向它）。
    for index, name in enumerate(appconfig.ASR_ORDER):
        preset = appconfig.ASR_PRESETS[name]
        radio = ttk.Radiobutton(frm, text=preset["label"], variable=asr_key, value=name)
        radio.grid(row=8 + index, column=0, columnspan=3, sticky="w")
        asr_radios[name] = radio

    asr_url_var, asr_url_entry = field(12, "ASR 地址", cfg["asr"]["url"])
    asr_model_var, asr_model_entry = field(13, "ASR 模型", cfg["asr"]["model"])
    asr_k_var, asr_k_entry = field(14, "ASR Key", cfg["asr"]["key"], show="•")

    note = ttk.Label(frm, text="", foreground="#666", wraplength=470, justify="left")
    note.grid(row=15, column=0, columnspan=3, sticky="w", pady=(6, 0))

    status = ttk.Label(frm, text="", wraplength=470, justify="left")
    status.grid(row=16, column=0, columnspan=3, sticky="w", pady=(6, 2))

    def collect() -> dict:
        provider = appconfig.ASR_PRESETS[asr_key.get()]["provider"]
        key = asr_k_var.get().strip()
        if asr_key.get() == "deepseek":
            # DeepSeek 的 ASR 和翻译是同一个账号同一把 key，不必让用户填两遍
            key = key_var.get().strip()
        return {
            "schema": appconfig.SCHEMA,
            "mt": {"mode": mode.get(), "url": url_var.get().strip(),
                   "model": model_var.get().strip(), "key": key_var.get().strip()},
            "asr": {"provider": provider, "url": asr_url_var.get().strip(),
                    "model": asr_model_var.get().strip(), "key": key},
        }

    def apply_mt_preset(*_):
        if mode.get() == appconfig.MODE_OFFICIAL:
            url_var.set(appconfig.OFFICIAL_PRESET["url"])
            model_var.set(appconfig.OFFICIAL_PRESET["model"])
        else:
            url_var.set(appconfig.DEFAULTS["mt"]["url"])
            model_var.set(appconfig.DEFAULTS["mt"]["model"])
        refresh_asr()

    def apply_asr_preset(*_):
        preset = appconfig.ASR_PRESETS[asr_key.get()]
        asr_url_var.set(preset["url"])
        asr_model_var.set(preset["model"])
        refresh_asr()

    def refresh_asr():
        """按当前选择把不相关的输入框置灰，别让人对着空框猜要填什么。"""
        choice = asr_key.get()
        local = choice == "local"
        # 本地模式模型名没意义；DeepSeek 不吃模型名和自定义 key
        for widget, enabled in ((asr_model_entry, not local and choice != "deepseek"),
                                (asr_k_entry, choice not in ("local", "deepseek")),
                                (asr_url_entry, True)):
            widget.state(["!disabled"] if enabled else ["disabled"])
        if local:
            note.configure(text="本地识别要在中继这台机器上跑 relay/asr_server.py"
                                "（需要 faster-whisper，第一次启动会下模型）。")
        elif choice == "deepseek":
            note.configure(text="沿用上面翻译填的那把 key，不需要再填一次。"
                                "按音频时长计费，折后 ¥0.39/小时（1 小时约 4 毛）。"
                                "官方接口不收提示词，车间术语表对它无效。")
        elif choice == "groq":
            note.configure(text="在 console.groq.com 免费申请 key，有每日额度上限。")
        else:
            note.configure(text="填任意 OpenAI 兼容的 /audio/transcriptions 地址，"
                                "例如硅基流动或自建 whisper 服务。")

    mode.trace_add("write", apply_mt_preset)
    asr_key.trace_add("write", apply_asr_preset)
    refresh_asr()

    def report(ok: bool, message: str) -> None:
        status.configure(text=("✔ " if ok else "✘ ") + message,
                         foreground="#0a7" if ok else "#b3261e")
        state["busy"] = False
        test_btn.state(["!disabled"])
        save_btn.state(["!disabled"])

    def do_test() -> None:
        if state["busy"]:
            return
        state["busy"] = True
        test_btn.state(["disabled"])
        save_btn.state(["disabled"])
        status.configure(text="正在测试…", foreground="#666")
        snapshot = collect()

        def work():
            ok_mt, msg_mt = test_mt(snapshot)
            ok_asr, msg_asr = test_asr(snapshot)
            text = f"翻译：{msg_mt}　｜　识别：{msg_asr}"
            root.after(0, lambda: report(ok_mt and ok_asr, text))

        threading.Thread(target=work, daemon=True).start()

    def do_save() -> None:
        snapshot = collect()
        if not snapshot["mt"]["url"].startswith(("http://", "https://")):
            messagebox.showerror("地址不对", "端点地址要以 http:// 或 https:// 开头")
            return
        if not snapshot["mt"]["model"]:
            messagebox.showerror("缺模型名", "模型名不能为空")
            return
        if (snapshot["mt"]["mode"] == appconfig.MODE_OFFICIAL
                and not snapshot["mt"]["key"]):
            messagebox.showerror("缺 API Key", "选了官方 API 就必须填 API key")
            return
        asr = snapshot["asr"]
        if not asr["url"].startswith(("http://", "https://")):
            messagebox.showerror("ASR 地址不对", "识别地址要以 http:// 或 https:// 开头")
            return
        if asr["provider"] != "local" and not asr["key"]:
            messagebox.showerror("缺识别 Key", "云端识别要填 key")
            return
        state["result"] = snapshot
        root.destroy()

    def do_cancel() -> None:
        state["result"] = None
        root.destroy()

    buttons = ttk.Frame(frm)
    buttons.grid(row=17, column=0, columnspan=3, sticky="e", pady=(10, 0))
    test_btn = ttk.Button(buttons, text="测试连接", command=do_test)
    test_btn.grid(row=0, column=0, padx=6)
    save_btn = ttk.Button(buttons, text="保存并启动", command=do_save)
    save_btn.grid(row=0, column=1, padx=6)
    ttk.Button(buttons, text="取消", command=do_cancel).grid(row=0, column=2)

    url_entry.focus_set()
    root.bind("<Return>", lambda _e: do_save())
    root.bind("<Escape>", lambda _e: do_cancel())
    root.mainloop()
    return state["result"]


# --------------------------------------------------------------- 控制台兜底

def _ask(prompt: str, default: str) -> str:
    suffix = f" [{default}]" if default else ""
    try:
        raw = input(f"{prompt}{suffix}: ").strip()
    except EOFError:
        return default
    return raw or default


def _run_console(cfg: dict) -> dict | None:
    mt = cfg["mt"]
    print("\n=== 随声译 · 首次运行设置 ===")
    print("翻译：1) 本地 / 自建 OpenAI 兼容端点   2) DeepSeek 官方 API")
    choice = _ask("选哪个", "2" if mt["mode"] == appconfig.MODE_OFFICIAL else "1")
    preset = appconfig.OFFICIAL_PRESET if choice.strip() == "2" else appconfig.DEFAULTS["mt"]
    mode = preset["mode"]

    url = _ask("端点地址", preset["url"])
    model = _ask("模型名", preset["model"])
    if mode == appconfig.MODE_OFFICIAL:
        # getpass 不回显：终端历史里留一个 key 是最常见的事故来源
        key = getpass.getpass("API Key（输入时不显示）: ").strip()
    else:
        key = getpass.getpass("API Key（端点免鉴权就直接回车）: ").strip()

    # 菜单直接从预设表生成，免得以后加一档要改两处（还会忘）。
    # 文案取全名括号前那半截，控制台一行放得下。
    menu = "   ".join(
        f"{i}) {appconfig.ASR_PRESETS[n]['label'].split('（')[0]}"
        for i, n in enumerate(appconfig.ASR_ORDER, 1))
    print("语音识别：" + menu)
    names = appconfig.ASR_ORDER
    picked = _ask("选哪个", str(names.index(_asr_preset_of(cfg)) + 1))
    try:
        asr_name = names[int(picked.strip()) - 1]
    except (ValueError, IndexError):
        asr_name = appconfig.ASR_ORDER[0]
    asr_preset = appconfig.ASR_PRESETS[asr_name]
    asr_url = _ask("ASR 地址", asr_preset["url"] or cfg["asr"]["url"])
    asr_model = asr_preset["model"]
    if asr_name == "openai":
        asr_model = _ask("ASR 模型名", cfg["asr"]["model"])
    asr_provider = asr_preset["provider"]
    asr_key = ""
    if asr_provider == "deepseek":
        asr_key = key
    elif asr_provider != "local":
        asr_key = getpass.getpass("ASR Key（输入时不显示）: ").strip()

    snapshot = {
        "schema": appconfig.SCHEMA,
        "mt": {"mode": mode, "url": url, "model": model, "key": key},
        "asr": {"provider": asr_provider, "url": asr_url,
                "model": asr_model, "key": asr_key},
    }
    ok_mt, msg_mt = test_mt(snapshot)
    ok_asr, msg_asr = test_asr(snapshot)
    print(f"  翻译：{'OK' if ok_mt else '失败'} - {msg_mt}")
    print(f"  识别：{'OK' if ok_asr else '失败'} - {msg_asr}")
    if not (ok_mt and ok_asr):
        again = _ask("有项目没通，仍旧保存吗？(y/N)", "n").lower()
        if not again.startswith("y"):
            return None
    return snapshot
