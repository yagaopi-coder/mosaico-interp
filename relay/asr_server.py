# -*- coding: utf-8 -*-
"""Mosaico 专用 ASR（faster-whisper，CPU int8）。

与 ERP 那个 :8900 的区别只有一处，但很关键：**不带固定 initial_prompt**。
ERP 版写死了 `initial_prompt="以下是普通话简体中文的ERP系统指令。"`，
实测会把英文语音往中文词上带（同传场景里中英混说是常态，必须干净）。

POST /asr   multipart: file=音频(wav|mp3|webm|flac)
                       language=zh|en|ja|auto
                       initial_prompt=...（仅在语言匹配 prompt_lang 时生效）
                       prompt_lang=zh（默认）
                       hint=zh（auto 模式下低置信度时的兜底语言）
GET  /health

language=auto 的实现（2026-11-29 定版）：
  先用 tiny 跑一遍 `detect_language`（实测 200~215 ms，zh/en 全对 p=0.997），
  拿到语言后再让 small **显式**转写。绝不能直接把 language=None 丢给 small：
    - `language=None` 每句多花 700 ms（1806 ms vs 1103 ms），因为它检测完还要
      重跑一遍解码；
    - 更致命的是猜错的代价——英文音频被按 zh 转写实测 10273 ms，输出还是
      `'他rowed hole is out of tolerance'` 这种乱码。
  所以"自动"必须是"廉价判定 + 显式转写"，而不是 whisper 自带的 auto。

环境变量：
  ASR_MODEL        转写模型（默认 small）
  ASR_DETECT_MODEL 判定模型（默认 tiny；设成空串可关闭，退回 whisper 自带 auto）
  ASR_DETECT_MIN   判定最低置信度（默认 0.5，低于此值用 hint 兜底）
"""

import os
import pathlib
import tempfile
import time

from fastapi import FastAPI, File, Form, UploadFile
from faster_whisper import WhisperModel

MODEL_SIZE = os.environ.get("ASR_MODEL", "small")
DETECT_MODEL = os.environ.get("ASR_DETECT_MODEL", "tiny")
DETECT_MIN = float(os.environ.get("ASR_DETECT_MIN", "0.5"))
# 解码线程数。实测（7 s 中文、int8、beam_size=1）：
#   默认(0) 1447 ms / 4 线程 1271 ms / 8 线程 1251 ms / 12 线程 2507 ms
# 12 反而崩一半——同机还在跑 TensorFold 和旧 ASR 容器，线程开满就互相抢。
# 所以封顶 8，不是越多越好。
CPU_THREADS = int(os.environ.get("ASR_CPU_THREADS", "8"))
# Silero VAD 前置过滤。中继自己已经做了断句和尾静音裁剪，这里再跑一遍 VAD
# 是重复劳动：实测同一段中文 vad=True 1521~1607 ms，vad=False 1299~1344 ms，
# 省 250 ms，**文本一字不差**（螺纹孔/件/返工都对）。留下开关，真在噪声里
# 出现幻觉再打开。
VAD_FILTER = os.environ.get("ASR_VAD", "0") not in ("", "0", "false", "False")

app = FastAPI()
_model = None
_detect_model = None


def get_model():
    global _model
    if _model is None:
        _model = WhisperModel(
            MODEL_SIZE,
            device="cpu",
            compute_type="int8",
            download_root="/data",
            cpu_threads=CPU_THREADS,
        )
    return _model


def get_detect_model():
    """tiny 只用来判语言。单独一个实例，不跟 small 抢同一个对象。"""
    global _detect_model
    if _detect_model is None:
        if not DETECT_MODEL:
            return None
        _detect_model = WhisperModel(
            DETECT_MODEL,
            device="cpu",
            compute_type="int8",
            download_root="/data",
            cpu_threads=max(1, CPU_THREADS // 2),
        )
    return _detect_model


@app.on_event("startup")
def preload():
    get_model()
    get_detect_model()


@app.get("/health")
def health():
    return {
        "ok": True,
        "loaded": _model is not None,
        "model": MODEL_SIZE,
        "detect_model": DETECT_MODEL if _detect_model is not None else "",
        "cpu_threads": CPU_THREADS,
        "vad_filter": VAD_FILTER,
    }


def _detect(audio, hint):
    """返回 (语言, 置信度, 耗时毫秒)。判定失败就退回 hint，绝不抛异常。"""
    model = get_detect_model()
    if model is None:
        return None, 0.0, 0.0
    t0 = time.monotonic()
    try:
        lang, prob, _ = model.detect_language(audio)
    except Exception:
        return None, 0.0, (time.monotonic() - t0) * 1000
    ms = (time.monotonic() - t0) * 1000
    if prob < DETECT_MIN and hint:
        # 极短句（"OK"）、纯噪声、两人同时说话时置信度会掉下来。
        # 这时沿用上一句的语言，比赌一个 0.3 的猜测稳。
        return hint, prob, ms
    return lang, prob, ms


@app.post("/asr")
async def asr(
    file: UploadFile = File(...),
    language: str = Form("zh"),
    initial_prompt: str = Form(""),
    prompt_lang: str = Form("zh"),
    hint: str = Form(""),
):
    suffix = pathlib.Path(file.filename or "a.wav").suffix or ".wav"
    data = await file.read()
    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as f:
        f.write(data)
        path = f.name
    try:
        auto = language in ("auto", "")
        detect_ms = 0.0
        prob = 1.0
        detected = ""
        audio = None

        if auto:
            # 先解码一次，判定和转写共用同一份数组，避免重复解码。
            from faster_whisper import decode_audio

            audio = decode_audio(path, sampling_rate=16000)
            guess, prob, detect_ms = _detect(audio, hint)
            if guess:
                detected = guess
                language = guess
            else:
                audio = None  # 没有判定模型：把 auto 原样交给 whisper

        # 领域提示词只对匹配的语言生效。英文方向挂中文提示词实测不会带偏，
        # 但没必要冒险——判定出来的语言不是 zh，就把提示词丢掉。
        prompt = initial_prompt if (initial_prompt and language == prompt_lang) else ""

        # condition_on_previous_text=False：断句之间不互相"提词"，
        # 否则上一句的猜测会被带进下一句，同传里表现为越译越离谱。
        segments, info = get_model().transcribe(
            audio if audio is not None else path,
            language=None if language in ("auto", "") else language,
            vad_filter=VAD_FILTER,
            beam_size=1,
            condition_on_previous_text=False,
            without_timestamps=True,
            initial_prompt=prompt or None,
        )
        text = "".join(s.text for s in segments).strip()
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
    return {
        "text": text,
        "language": info.language,
        "detected": detected,
        "prob": round(prob, 3),
        "detect_ms": round(detect_ms),
        "duration": round(info.duration, 2),
    }
