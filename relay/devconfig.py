# -*- coding: utf-8 -*-
"""设备侧可写的配置面：让手机 App 通过**已鉴权的 8443 通道**改 MT / ASR 密钥。

2026-12-02 立，配套「随声译」安卓版设置页（老板要求"可以自主配置 ds api key"）。

三条设计约束（写给以后改这里的人）：

1. **不开 8782 管理面**。FEATURES 文档里那套 HTTP 管理面要暴露公网，
   而"能改模型配置"等于"能烧钱"。8443 已有 hello 口令鉴权，复用它＝零新增攻击面。
2. **密钥只落中继**（`~/.mosaico/config.json`）。App 侧永不持久化，
   `get_config` 只回 `****后4位`。手机丢了不等于额度丢了。
3. **改完不重启**。`relay_pipeline.Translator.__init__` 每次构造都重新解析端点，
   而 `Interpreter` 每会话新建 → 只要改 `os.environ`，下一个会话就生效。
   唯一的例外是 ASR 的 `ASR_KEY`（模块级常量），要顺手改模块属性。
"""

import os
import sys
import time
import urllib.error
import urllib.request

import appconfig

SCOPES = ("mt", "asr")
DEFAULT_PROBE_URL = "https://api.deepseek.com/v1/chat/completions"
DEFAULT_PROBE_MODEL = "deepseek-flash"


def mask(key: str) -> str:
    """只回后 4 位。空串回空串，短 key 回全星号，绝不回原文。"""
    key = (key or "").strip()
    if not key:
        return ""
    if len(key) <= 8:
        return "*" * len(key)
    return "*" * (len(key) - 4) + key[-4:]


def _rp():
    """取已导入的 relay_pipeline；没导入就返回 None（配置面不该反过来触发重依赖）。"""
    return sys.modules.get("relay_pipeline")


def _official_url_model():
    rp = _rp()
    url = getattr(rp, "MT_OFFICIAL_URL", DEFAULT_PROBE_URL) if rp else DEFAULT_PROBE_URL
    model = getattr(rp, "MT_OFFICIAL_MODEL", DEFAULT_PROBE_MODEL) if rp else DEFAULT_PROBE_MODEL
    return url, model


def current_keys() -> dict:
    """当前生效的 key（明文），只在本进程内部用，不往外发。"""
    rp = _rp()
    mt = ""
    if rp is not None:
        try:
            mt = rp.mt_endpoint()[2]
        except Exception:
            mt = ""
    mt = mt or os.environ.get("MOSAICO_MT_KEY", "").strip()
    asr = os.environ.get("MOSAICO_ASR_KEY", "").strip()
    if rp is not None:
        asr = getattr(rp, "ASR_KEY", "") or asr
    return {"mt": mt, "asr": asr}


def describe() -> dict:
    """给 App 的只读配置快照。注意：**没有任何明文字段**。"""
    rp = _rp()
    keys = current_keys()
    url, model = _official_url_model()
    mode = getattr(rp, "MT_MODE", os.environ.get("MOSAICO_MT_MODE", "official")) if rp else \
        os.environ.get("MOSAICO_MT_MODE", "official")
    return {
        "t": "config",
        "mt": {
            "mode": mode,
            "url": getattr(rp, "MT_OFFICIAL_URL", url) if mode == "official" else
                   getattr(rp, "MT_LOCAL_URL", ""),
            "model": model,
            "key_masked": mask(keys["mt"]),
            "key_set": bool(keys["mt"]),
        },
        "asr": {
            "provider": getattr(rp, "ASR_PROVIDER", os.environ.get("MOSAICO_ASR_PROVIDER", "deepseek"))
                        if rp else os.environ.get("MOSAICO_ASR_PROVIDER", "deepseek"),
            "model": getattr(rp, "ASR_MODEL", os.environ.get("MOSAICO_ASR_MODEL", "")) if rp else "",
            "key_masked": mask(keys["asr"]),
            "key_set": bool(keys["asr"]),
        },
        "path": str(appconfig.config_path()),
    }


def probe(key: str, url: str | None = None, model: str | None = None,
          timeout: float = 12.0) -> tuple[bool, str]:
    """拿 1 个 token 真调一次，确认 key 能用。宁可在设置页报错，也别让用户存个死 key。"""
    import json  # 局部导入：这个模块在服务启动早期就被 import，别拉高冷启动
    url = url or DEFAULT_PROBE_URL
    model = model or DEFAULT_PROBE_MODEL
    body = {
        "model": model,
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 1,
        "stream": False,
    }
    req = urllib.request.Request(
        url, data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + key},
    )
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp.read()
        return True, "ok %.0f ms" % ((time.monotonic() - t0) * 1000)
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:160]
        except Exception:
            pass
        return False, "HTTP %s %s" % (exc.code, detail)
    except Exception as exc:
        return False, "%s: %s" % (type(exc).__name__, exc)


def apply(scope: str, key: str, model: str | None = None, do_probe: bool = True) -> dict:
    """校验 → 试调 → 落盘 → 立即生效（不重启）。返回给 App 的 ack。"""
    import json
    scope = (scope or "mt").strip().lower()
    if scope not in SCOPES:
        raise ValueError("scope 只能是 mt / asr")
    key = (key or "").strip()
    if not key:
        raise ValueError("key 为空")
    if len(key) < 16 or not key.startswith("sk-"):
        raise ValueError("key 格式不对（应以 sk- 开头且长度 ≥16）")

    url, model_default = _official_url_model()
    model = model or model_default

    detail = "跳过试调"
    if do_probe:
        ok, detail = probe(key, url if scope == "mt" else None,
                           model if scope == "mt" else None)
        if not ok:
            return {"t": "config_ack", "ok": False, "scope": scope,
                    "error": "key 试调失败", "detail": detail}

    # 1) 落盘（结构照 appconfig 的 schema，别自己另起一套）
    cfg = appconfig.load() or {}
    sec = cfg.setdefault(scope, {})
    sec["key"] = key
    if scope == "mt" and model:
        sec["model"] = model
    appconfig.save(cfg)

    # 2) 立即生效（不重启）
    if scope == "mt":
        os.environ["MOSAICO_MT_KEY"] = key
        if model:
            os.environ["MOSAICO_MT_OFFICIAL_MODEL"] = model
            rp = _rp()
            if rp is not None:
                rp.MT_OFFICIAL_MODEL = model
    else:
        os.environ["MOSAICO_ASR_KEY"] = key
        rp = _rp()
        if rp is not None:
            # ASR_KEY 是模块级常量（relay_pipeline 第 70 行），必须改模块属性
            rp.ASR_KEY = key

    return {"t": "config_ack", "ok": True, "scope": scope,
            "key_masked": mask(key), "model": model, "probe": detail}
