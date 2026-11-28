#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""发布前密钥扫描：仓库文件 + 固件二进制。

用法:
    python tools/security/scan_secrets.py .                    # 扫仓库
    python tools/security/scan_secrets.py . --include-tests    # 连测试夹具一起扫
    python tools/security/scan_secrets.py --binary build/mosaico_interp.bin

退出码: 0 无命中, 1 有命中（可用于 CI 与发布前门禁）。

设计原则:
  1. 只报告位置与脱敏片段，绝不把密钥原文打到终端或日志。
  2. 默认跳过 vendor / 构建产物 / 子模块，避免噪声掩盖真问题。
  3. 白名单是“路径 + 规则名”的显式条目，不允许整目录忽略。
"""
from __future__ import annotations

import argparse
import os
import re
import sys

SKIP_DIRS = {
    ".git", ".venv", "venv", "build", "build-sim", "build_uart", "build_usj",
    "managed_components", "node_modules", "__pycache__", ".pytest_cache",
    ".ruff_cache", ".cache", "submodule", "docs/metrics",
}

TEXT_EXT = {
    ".c", ".h", ".cpp", ".hpp", ".py", ".md", ".json", ".jsonc", ".yaml", ".yml",
    ".txt", ".cmake", ".defaults", ".csv", ".toml", ".ini", ".cfg", ".sh", ".bat",
}

RULES = [
    ("api-key", re.compile(r"sk-[A-Za-z0-9]{16,}")),
    ("aws-key", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("private-key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("env-assignment", re.compile(r"[A-Z_]*API_KEY\s*=\s*[\"'][^\"'\s]{8,}[\"']")),
    ("password-literal", re.compile(r"(?i)\b(?:password|passwd|pwd)\s*[:=]\s*[\"'][^\"'\s]{4,}[\"']")),
    ("internal-ip", re.compile(r"\b(?:111\.111\.111|10\.10\.(?:10|20)|100\.64\.0)\.\d{1,3}\b")),
    ("tunnel-host", re.compile(r"\b[a-z0-9-]+\.sslip\.io\b|\b[a-z0-9.-]+\.ts\.net\b", re.I)),
]

BYTE_RULES = [
    ("api-key", re.compile(rb"sk-[A-Za-z0-9]{16,}")),
    ("aws-key", re.compile(rb"AKIA[0-9A-Z]{16}")),
    ("private-key", re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("internal-ip", re.compile(rb"(?:111\.111\.111|10\.10\.(?:10|20)|100\.64\.0)\.\d{1,3}")),
    ("tunnel-host", re.compile(rb"[a-z0-9-]+\.sslip\.io")),
]

MAX_FILE = 4 * 1024 * 1024


def mask(value: str) -> str:
    value = value.strip()
    if len(value) <= 6:
        return "***"
    return value[:4] + "***" + f"(len={len(value)})"


def load_allowlist(root: str) -> set[tuple[str, str]]:
    path = os.path.join(root, "tools", "security", "allowlist.txt")
    entries: set[tuple[str, str]] = set()
    if not os.path.isfile(path):
        return entries
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.split("#", 1)[0].strip()
            if not line or ":" not in line:
                continue
            rel, rule = line.rsplit(":", 1)
            entries.add((rel.strip(), rule.strip()))
    return entries


def iter_files(root: str):
    for current, dirs, files in os.walk(root):
        rel_dir = os.path.relpath(current, root).replace("\\", "/")
        kept = []
        for name in dirs:
            rel = name if rel_dir == "." else f"{rel_dir}/{name}"
            if name in SKIP_DIRS or rel in SKIP_DIRS:
                continue
            kept.append(name)
        dirs[:] = kept
        for name in files:
            full = os.path.join(current, name)
            if os.path.getsize(full) > MAX_FILE:
                continue
            if os.path.splitext(name)[1].lower() not in TEXT_EXT:
                continue
            yield full, os.path.relpath(full, root).replace("\\", "/")


def scan_tree(root: str, allowlist: set[tuple[str, str]]) -> list[str]:
    findings = []
    for full, rel in iter_files(root):
        try:
            with open(full, encoding="utf-8", errors="ignore") as handle:
                for lineno, line in enumerate(handle, 1):
                    for rule_name, pattern in RULES:
                        found = pattern.search(line)
                        if not found or (rel, rule_name) in allowlist:
                            continue
                        findings.append(f"{rel}:{lineno}  [{rule_name}]  {mask(found.group(0))}")
        except OSError as exc:
            findings.append(f"{rel}  [unreadable]  {exc}")
    return findings


def scan_binary(path: str) -> list[str]:
    """固件里不该出现任何可读密钥；命中即视为打包事故。"""
    findings = []
    with open(path, "rb") as handle:
        blob = handle.read()
    for rule_name, pattern in BYTE_RULES:
        for match in pattern.finditer(blob):
            snippet = blob[match.start():match.start() + 96].split(b"\x00")[0]
            findings.append(
                f"{path}  [{rule_name}] @0x{match.start():06x}  {mask(snippet.decode('utf-8', 'ignore'))}"
            )
    return findings


def main() -> int:
    parser = argparse.ArgumentParser(description="发布前密钥扫描")
    parser.add_argument("root", nargs="?", default=".", help="仓库根目录")
    parser.add_argument("--binary", action="append", default=[], help="额外扫描的固件文件")
    parser.add_argument("--include-tests", action="store_true", help="连标题/夹具一起扫（默认不跳过）")
    args = parser.parse_args()

    root = os.path.abspath(args.root)
    allowlist = load_allowlist(root)
    findings = scan_tree(root, allowlist) if not args.include_tests else scan_tree(root, set())
    for binary in args.binary:
        if os.path.isfile(binary):
            findings += scan_binary(binary)
        else:
            findings.append(f"{binary}  [missing]  固件不存在，跳过硬扫")

    if not findings:
        print(f"OK  未发现密钥或内网信息（规则 {len(RULES)} 条，白名单 {len(allowlist)} 条）")
        return 0

    print(f"FAIL  发现 {len(findings)} 处可疑内容：")
    for item in findings:
        print("  " + item)
    print("\n处理方式：删掉硬编码 → 改从环境变量读 → 在 tools/security/allowlist.txt 里按"
          "\"路径:规则名\"逐条说明（禁止整目录忽略）")
    return 1


if __name__ == "__main__":
    sys.exit(main())
