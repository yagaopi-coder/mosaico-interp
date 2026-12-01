#!/usr/bin/env python3
"""切换设备固件里的中继地址（改 relay_config.local.h，然后重编译烧写）。

为什么需要这个脚本：中继地址是**编译期常量**，不是运行时配置。所以"出门前
切到香港机房"并不是改一台服务器就行，而是必须改固件 + 重新烧写。手动改容易
漏（忘了改端口、改了注释行、忘了重编译），这个脚本把地址和端口一起改掉并校验。

用法：
    python set_relay.py                  # 看当前地址
    python set_relay.py tencent          # 国内用（默认，腾讯云）
    python set_relay.py hongkong         # 出境用（香港）
    python set_relay.py lan              # 家里/车间局域网调试对照
    python set_relay.py 1.2.3.4 8780     # 任意地址

改完之后必须重编译烧写（脚本会把命令打出来）。只改 C 代码不需要动 UI 分区，
用 app-update 就够；动 UI 才要 system-update。
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from pathlib import Path

# 三个机房的实测结论（2026-11-30）：
#   tencent  : 境内，上行 31 KB/s 满速，edge-tts 出海使 TTS 慢 300~400 ms
#   hongkong : 跨境，晚高峰上行只剩 11 KB/s（只有 8.7 帧/s），链路会崩
#   lan      : 同网段 31 KB/s，但设备一出门就废，只作调试对照
#
# ⚠️ 这里只放**示例地址**（RFC 5737 documentation 段，不能真的连）。你自己的
# 服务器地址写到 relay_presets.local.json（已 gitignore），格式见
# relay_presets.sample.json。这样仓库可以公开，而本地用起来不用改代码。
PRESETS = {
    "tencent": ("203.0.113.10", 8443, "境内云（示例地址）"),
    "hongkong": ("198.51.100.10", 8780, "香港/境外（示例地址）"),
    "lan": ("192.0.2.10", 8780, "局域网调试（示例地址）"),
}

HERE = Path(__file__).resolve()
CONF = HERE.parents[1] / "main" / "relay_config.local.h"
LOCAL_PRESETS = HERE.parents[1] / "relay_presets.local.json"


def load_local_presets() -> None:
    """本地私有地址覆盖示例值。文件不存在就用示例（打印时会提示）。"""
    if not LOCAL_PRESETS.exists():
        return
    try:
        data = json.loads(LOCAL_PRESETS.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"⚠️ {LOCAL_PRESETS.name} 解析失败，忽略：{exc}")
        return
    for name, item in data.items():
        if not isinstance(item, dict):
            continue
        host, port = item.get("host"), item.get("port")
        if not host or not port:
            continue
        PRESETS[name] = (str(host), int(port), str(item.get("note", "")))



def read_current(text: str) -> tuple[str, int]:
    host = re.search(r'#define\s+APP_RELAY_HOST\s+"([^"]+)"', text)
    port = re.search(r"#define\s+APP_RELAY_PORT\s+(\d+)", text)
    if not host or not port:
        raise SystemExit(f"在 {CONF} 里找不到 APP_RELAY_HOST / APP_RELAY_PORT")
    return host.group(1), int(port.group(1))


def main() -> int:
    ap = argparse.ArgumentParser(add_help=True)
    ap.add_argument("target", nargs="?", help="预设名（tencent/hongkong/lan）或 IP")
    ap.add_argument("port", nargs="?", type=int, help="目标端口（给出 IP 时必填）")
    args = ap.parse_args()

    load_local_presets()

    if not CONF.exists():
        raise SystemExit(f"找不到 {CONF}")

    text = CONF.read_text(encoding="utf-8")
    cur_host, cur_port = read_current(text)
    print(f"当前中继：{cur_host}:{cur_port}   ({CONF})")
    if not LOCAL_PRESETS.exists():
        print(f"提示：没找到 {LOCAL_PRESETS.name}，下面列的是示例地址；"
              f"把你自己的写进去（格式见 relay_presets.sample.json）")


    if not args.target:
        print("\n可用预设：")
        for name, (h, p, note) in PRESETS.items():
            mark = " ←当前" if (h, p) == (cur_host, cur_port) else ""
            print(f"  {name:9s} {h}:{p}   {note}{mark}")
        return 0

    if args.target in PRESETS:
        host, port, note = PRESETS[args.target]
        print(f"目标：{note} -> {host}:{port}")
    else:
        if args.port is None:
            raise SystemExit("给 IP 时必须同时给端口，例如：set_relay.py 1.2.3.4 8780")
        host, port = args.target, args.port

    if (host, port) == (cur_host, cur_port):
        print("地址没变，不需要重编译。")
        return 0

    # 只替换 #define 那两行，注释里出现的旧地址保持原样（它们是历史记录）
    new = re.sub(r'(#define\s+APP_RELAY_HOST\s+")[^"]+(")',
                 lambda m: m.group(1) + host + m.group(2), text)
    new = re.sub(r"(#define\s+APP_RELAY_PORT\s+)\d+",
                 lambda m: m.group(1) + str(port), new)
    if new == text:
        raise SystemExit("替换后内容没变，检查文件格式")

    shutil.copy2(CONF, CONF.with_suffix(".h.bak"))
    CONF.write_text(new, encoding="utf-8")
    got_host, got_port = read_current(CONF.read_text(encoding="utf-8"))
    if (got_host, got_port) != (host, port):
        raise SystemExit(f"回读不一致：{got_host}:{got_port}")
    print(f"已改并回读校验通过：{got_host}:{got_port}")
    print(f"旧文件备份在 {CONF.with_suffix('.h.bak')}")
    print(
        "\n接下来（在 PowerShell 里，IDF 工具链在 C:\\espm）：\n"
        '  $env:IDF_TOOLS_PATH = "C:\\espm"\n'
        '  $env:PATH = "C:\\espm\\python_env\\idf6.2_py3.11_env\\Scripts;" + $env:PATH\n'
        "  . C:\\Users\\38228\\WorkBuddy\\Claw\\esp-idf-mosaico\\export.ps1 | Out-Null\n"
        "  Set-Location projects\\mosaico_interp\\build\n"
        "  ninja mosaico_interp.elf; ninja gen_mosaico_interp_binary\n\n"
        "然后回到工作区根目录：\n"
        "  python mosaico.py iris app-update --project projects/mosaico_interp --skip-build\n"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
