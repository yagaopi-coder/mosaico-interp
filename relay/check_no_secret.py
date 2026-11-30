#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""发布/备份/提交前自查：仓库里不许出现任何 API key。

用法：
    python relay/check_no_secret.py            # 扫仓库根目录
    python relay/check_no_secret.py <目录>      # 扫指定目录（比如打包前的临时目录）

退出码 0 = 干净，1 = 发现问题（可以直接挂在 pre-commit / 备份脚本里）。

为什么要单独一个脚本：密钥一旦进了 git 历史或发布包，就撤不回来了 ——
删掉文件只是让它不在最新提交里，历史里照样 clone 得到。所以要在**出门之前**
挡住，而不是出事之后再补救。

它只做一件窄事：认 `sk-` 开头的密钥样式，以及本项目中 MT 密钥的几种写法。
不假装是通用 DLP。
"""
from __future__ import annotations

import os
import re
import sys

# DeepSeek / OpenAI 风格的密钥：sk- 后面跟一长串字母数字
PATTERNS = [
    ("api key", re.compile(r"sk-[A-Za-z0-9_\-]{16,}")),
    # .env 风格赋值。值必须**长得像真密钥**：文档里 "sk-..." / "sk-xxx" 这类
    # 占位符（带点或太短）不算 —— 否则每次扫描都会在教程段落上误报，
    # 报多了就没人看这个脚本了。
    ("env key", re.compile(
        r"(?:MOSAICO_MT_KEY|DEEPSEEK_API_KEY|OPENAI_API_KEY)\s*=\s*([A-Za-z0-9_\-]{16,})")),
]

SKIP_DIRS = {".git", "build", "managed_components", "__pycache__", ".codex-runs",
             "node_modules", ".gateway", "dist", ".tools"}
SKIP_EXT = {".bin", ".elf", ".a", ".o", ".obj", ".png", ".jpg", ".jpeg", ".gif",
            ".webp", ".mp3", ".wav", ".mp4", ".zip", ".gz", ".7z", ".pdf", ".ttf",
            ".otf", ".onnx", ".pt", ".gguf", ".gspb"}
# 这些文件本来就是"存密钥的地方"，允许存在，但必须被 .gitignore 排除。
SECRET_FILES = {"mt_secret.local", "mt_key", ".env"}


def scan(root: str):
    """返回 [(路径, 行号, 命中类型, 该行摘要)]。"""
    hits = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            if name in SECRET_FILES:
                continue
            if os.path.splitext(name)[1].lower() in SKIP_EXT:
                continue
            path = os.path.join(dirpath, name)
            try:
                if os.path.getsize(path) > 4 * 1024 * 1024:
                    continue
                with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                    for lineno, line in enumerate(fh, 1):
                        for label, pat in PATTERNS:
                            m = pat.search(line)
                            if m:
                                # 只报前缀，不把密钥本身又打到终端/日志里一遍
                                snippet = m.group(0)[:12] + "…"
                                hits.append((path, lineno, label, snippet))
                                break
            except OSError:
                continue
    return hits


def gitignore_covers_secret(root: str):
    """确认 .gitignore 把存密钥的文件排除了。"""
    gi = os.path.join(root, ".gitignore")
    try:
        text = open(gi, "r", encoding="utf-8", errors="ignore").read()
    except OSError:
        return False, "没有 .gitignore"
    missing = [f for f in ("mt_secret.local", "mt_key") if f not in text]
    if missing:
        return False, ".gitignore 没排除：" + "、".join(missing)
    return True, "ok"


def main():
    root = os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else os.path.abspath(
        os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
    print(f"扫描 {root}")
    hits = scan(root)
    for path, lineno, label, snippet in hits:
        rel = os.path.relpath(path, root)
        print(f"  [!] {rel}:{lineno}  {label}  {snippet}")
    ok, msg = gitignore_covers_secret(root)
    print(f".gitignore: {msg}")
    if hits:
        print(f"\n发现 {len(hits)} 处疑似密钥 —— 不要发布、不要提交、不要备份。")
        print("如果确实需要留档，请放到 relay/mt_secret.local（已被 .gitignore 排除）"
              "或环境变量 MOSAICO_MT_KEY。")
        return 1
    if not ok:
        print("\n没有发现密钥，但 .gitignore 的排除规则不完整。")
        return 1
    print("\n干净：没有发现密钥。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
