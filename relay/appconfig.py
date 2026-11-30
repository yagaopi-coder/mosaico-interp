#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""中继的本地配置（首次运行向导写出来的那一份）。

设计目标是**不动现有部署**：先写进 os.environ，再让 `relay_pipeline` 按原来的
方式读环境变量。顺序固定为

    命令行参数 / 已显式设置的环境变量  >  ~/.mosaico/config.json  >  代码里的默认值

所以老用法（`export MOSAICO_MT_MODE=official`、`relay/mt_secret.local`）照样生效，
配了文件的人也不用记环境变量名。

配置文件放在用户目录，**不是仓库里**：密钥写在仓库目录里，早晚会被
`git add -A` 或者打包带出去。这里给 0600（Windows 上 chmod 只能管住 ACL 的一部分，
但至少不会是 world-readable）。
"""

from __future__ import annotations

import json
import os
import pathlib
import tempfile

SCHEMA = "mosaico-relay/config/1"

# 两种翻译后端。mode 决定这份 endpoint 填到哪一组环境变量上，
# 而 url/model/key 只有一份——用户不需要理解"本地那套"和"官方那套"的区别。
MODE_LOCAL = "local"
MODE_OFFICIAL = "official"

DEFAULTS = {
    "schema": SCHEMA,
    "mt": {
        "mode": MODE_LOCAL,
        # 本机 TensorFold / 任何 OpenAI 兼容端点
        "url": "http://127.0.0.1:8888/v1/chat/completions",
        "model": "Qwen3.8-Flash-Next",
        "key": "",
    },
    "asr": {
        "url": "http://127.0.0.1:8902/asr",
    },
}

# 官方后端的预设值，向导选「DeepSeek 官方」时直接填进去。
OFFICIAL_PRESET = {
    "mode": MODE_OFFICIAL,
    "url": "https://api.deepseek.com/v1/chat/completions",
    "model": "deepseek-chat",
    "key": "",
}


def config_path() -> pathlib.Path:
    """MOSAICO_CONFIG 可以指到别处（测试/多实例用）。"""
    override = os.environ.get("MOSAICO_CONFIG", "").strip()
    if override:
        return pathlib.Path(override).expanduser()
    return pathlib.Path.home() / ".mosaico" / "config.json"


def load() -> dict | None:
    """读配置文件；不存在或坏了都返回 None，不抛异常。

    坏文件不静默删除——用户可能手改错了，向导会重新写一份覆盖它。
    """
    path = config_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or raw.get("schema") != SCHEMA:
        return None
    return raw


def merged(cfg: dict | None = None) -> dict:
    """把读到的配置叠在默认值上，缺字段不会 KeyError。"""
    base = json.loads(json.dumps(DEFAULTS))  # 深拷贝
    cfg = cfg if cfg is not None else load()
    if not cfg:
        return base
    mt = cfg.get("mt") if isinstance(cfg.get("mt"), dict) else {}
    for field in ("mode", "url", "model", "key"):
        value = mt.get(field)
        if isinstance(value, str) and (value.strip() or field == "key"):
            base["mt"][field] = value.strip() if field != "key" else value
    asr = cfg.get("asr") if isinstance(cfg.get("asr"), dict) else {}
    if isinstance(asr.get("url"), str) and asr["url"].strip():
        base["asr"]["url"] = asr["url"].strip()
    if base["mt"]["mode"] not in (MODE_LOCAL, MODE_OFFICIAL):
        base["mt"]["mode"] = MODE_LOCAL
    return base


def save(cfg: dict) -> pathlib.Path:
    """原子写入 + 0600。返回写到的路径。

    Windows 上 os.chmod 只认只读位，文件会落成 0666 —— 这不是漏洞：配置住在
    `%USERPROFILE%\\.mosaico\\`，NTFS 给个人目录的 ACL 本来就只允许本人和
    Administrators 读。POSIX 上则是实打实的 0600。
    """
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(cfg, ensure_ascii=False, indent=2) + "\n"

    # 先写临时文件再换名：中途崩了不会留下半截 JSON，导致下次启动读不出配置。
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".config-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path


def is_configured() -> bool:
    return load() is not None


def bootstrap(cfg: dict | None = None) -> dict:
    """把配置灌进 os.environ，**不覆盖已经显式设好的变量**。

    必须在 `import relay_pipeline` 之前调用：那边的 URL/模型都是模块级常量，
    导入时就定型了。
    """
    cfg = merged(cfg)
    mt = cfg["mt"]
    pairs = (
        (("MOSAICO_MT_MODE", mt["mode"]),
         ("MOSAICO_MT_KEY", mt["key"]),
         ("MOSAICO_MT_URL", mt["url"]),
         ("MOSAICO_MT_LOCAL_MODEL", mt["model"]))
        if mt["mode"] == MODE_LOCAL else
        (("MOSAICO_MT_MODE", mt["mode"]),
         ("MOSAICO_MT_KEY", mt["key"]),
         ("MOSAICO_MT_OFFICIAL_URL", mt["url"]),
         ("MOSAICO_MT_OFFICIAL_MODEL", mt["model"]))
    )
    for name, value in pairs:
        if name in os.environ:      # 显式设置优先
            continue
        if value or name == "MOSAICO_MT_KEY":
            os.environ[name] = value
    if "MOSAICO_ASR_URL" not in os.environ:
        os.environ["MOSAICO_ASR_URL"] = cfg["asr"]["url"]
    return cfg


def describe(cfg: dict | None = None) -> str:
    """给启动日志用的一行摘要。**不含密钥内容**，只说有没有。"""
    cfg = merged(cfg)
    mt = cfg["mt"]
    return (f"mode={mt['mode']} model={mt['model']} url={mt['url']} "
            f"key={'yes' if mt['key'] else 'no'} asr={cfg['asr']['url']}")
