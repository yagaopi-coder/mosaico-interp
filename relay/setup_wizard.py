#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""首次运行向导：让用户填自己的模型端点 / API key。

为什么要有这个：中继原来靠环境变量和手写的 `relay/mt_secret.local` 配密钥，
这是给做这个项目的人用的，不是给拿到固件的人用的。装上之后第一件事应该是
"填个 key 就能跑"，而不是"去读 README 找 export 语句"。

三种呈现方式，按可用性从好到差退：
   1. Tk 图形对话框（有 tkinter 且有显示）
   2. 控制台逐项问答（stdin 是终端）
   3. 什么都不做，返回 None —— 调用方打印一句提示，按默认值继续跑

第 3 种是给无人值守启动留的：定时任务、systemd、ssh 里跑脚本都不该被弹窗卡住。
"""

from __future__ import annotations

import getpass
import json
import sys
import threading
import time
import urllib.error
import urllib.request

import appconfig


def _base_of(url: str) -> str:
    """把 …/v1/chat/completions 或 …/asr 削成 host:port 那一截，用来测连通性。"""
    text = url.strip().rstrip("/")
    for tail in ("/v1/chat/completions", "/chat/completions", "/asr", "/health"):
        if text.endswith(tail):
            return text[: -len(tail)]
    return text


def _http(url: str, body: dict | None = None, key: str = "", timeout: float = 6.0):
    """最朴素的 HTTP 调用。这里不引 httpx：向导要能在只装了基础包的机器上跑。"""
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
    """先问 /health，问不到就退回看端口通不通。

    不拿真实音频去试：向导阶段还没麦克风，而且 whisper 冷启动要几秒，
    把一个"测试连接"按钮卡住不合适。
    """
    url = cfg["asr"]["url"]
    base = _base_of(url)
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

    frm = ttk.Frame(root, padding=18)
    frm.grid(row=0, column=0, sticky="nsew")
    frm.columnconfigure(1, weight=1)

    ttk.Label(frm, text="翻译用哪个模型？", font=("", 11, "bold")).grid(
        row=0, column=0, columnspan=2, sticky="w", pady=(0, 6))

    mode = tk.StringVar(value=mt["mode"])
    ttk.Radiobutton(frm, text="本地 / 自建 OpenAI 兼容端点（免密钥或用自己的 key）",
                    variable=mode, value=appconfig.MODE_LOCAL).grid(
        row=1, column=0, columnspan=2, sticky="w")
    ttk.Radiobutton(frm, text="DeepSeek 官方 API（需要 API key）",
                    variable=mode, value=appconfig.MODE_OFFICIAL).grid(
        row=2, column=0, columnspan=2, sticky="w", pady=(0, 10))

    def field(row: int, label: str, value: str, show: str | None = None):
        ttk.Label(frm, text=label).grid(row=row, column=0, sticky="e", padx=(0, 8), pady=4)
        var = tk.StringVar(value=value)
        entry = ttk.Entry(frm, textvariable=var, width=46, show=show or "")
        entry.grid(row=row, column=1, sticky="we", pady=4)
        return var, entry

    url_var, url_entry = field(3, "端点地址", mt["url"])
    model_var, model_entry = field(4, "模型名", mt["model"])
    key_var, _key_entry = field(5, "API Key", mt["key"], show="•")
    asr_var, _asr_entry = field(6, "ASR 地址", cfg["asr"]["url"])

    ttk.Label(frm, text="API Key 只存在这台机器的 ~/.mosaico/config.json，不会上传。",
              foreground="#666").grid(row=7, column=0, columnspan=2, sticky="w", pady=(4, 0))

    status = ttk.Label(frm, text="", wraplength=430, justify="left")
    status.grid(row=8, column=0, columnspan=2, sticky="w", pady=(8, 4))

    def apply_preset(*_):
        """切单选时把地址和模型名换成对应预设，用户仍可再改。"""
        if mode.get() == appconfig.MODE_OFFICIAL:
            url_var.set(appconfig.OFFICIAL_PRESET["url"])
            model_var.set(appconfig.OFFICIAL_PRESET["model"])
        else:
            url_var.set(appconfig.DEFAULTS["mt"]["url"])
            model_var.set(appconfig.DEFAULTS["mt"]["model"])

    mode.trace_add("write", apply_preset)

    def collect() -> dict:
        return {
            "schema": appconfig.SCHEMA,
            "mt": {
                "mode": mode.get(),
                "url": url_var.get().strip(),
                "model": model_var.get().strip(),
                "key": key_var.get().strip(),
            },
            "asr": {"url": asr_var.get().strip()},
        }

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
            text = f"翻译：{msg_mt}　｜　ASR：{msg_asr}"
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
        state["result"] = snapshot
        root.destroy()

    def do_cancel() -> None:
        state["result"] = None
        root.destroy()

    buttons = ttk.Frame(frm)
    buttons.grid(row=9, column=0, columnspan=2, sticky="e", pady=(10, 0))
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
    print("  1) 本地 / 自建 OpenAI 兼容端点")
    print("  2) DeepSeek 官方 API")
    choice = _ask("翻译用哪个模型", "2" if mt["mode"] == appconfig.MODE_OFFICIAL else "1")
    preset = appconfig.OFFICIAL_PRESET if choice.strip() == "2" else appconfig.DEFAULTS["mt"]
    mode = preset["mode"]

    url = _ask("端点地址", preset["url"])
    model = _ask("模型名", preset["model"])
    key = ""
    if mode == appconfig.MODE_OFFICIAL:
        # getpass 不回显：终端历史里留一个 key 是最常见的事故来源
        key = getpass.getpass("API Key（输入时不显示）: ").strip()
    else:
        key = getpass.getpass("API Key（端点免鉴权就直接回车）: ").strip()
    asr = _ask("ASR 地址", cfg["asr"]["url"])

    snapshot = {"schema": appconfig.SCHEMA,
                "mt": {"mode": mode, "url": url, "model": model, "key": key},
                "asr": {"url": asr}}
    ok_mt, msg_mt = test_mt(snapshot)
    ok_asr, msg_asr = test_asr(snapshot)
    print(f"  翻译：{'OK' if ok_mt else '失败'} - {msg_mt}")
    print(f"  ASR：{'OK' if ok_asr else '失败'} - {msg_asr}")
    if not (ok_mt and ok_asr):
        again = _ask("有项目没通，仍旧保存吗？(y/N)", "n").lower()
        if not again.startswith("y"):
            return None
    return snapshot
