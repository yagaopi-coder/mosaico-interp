# -*- coding: utf-8 -*-
"""Mosaico 专用 ASR（faster-whisper，CPU int8）。

与 ERP 那个 :8900 的区别只有一处，但很关键：**不带 initial_prompt**。
ERP 版写死了 `initial_prompt="以下是普通话简体中文的ERP系统指令。"`，
实测会把英文语音往中文词上带（同传场景里中英混说是常态，必须干净）。

POST /asr   multipart: file=音频(wav|mp3|webm|flac), language=zh|en|auto
GET  /health

环境变量：
  ASR_MODEL   faster-whisper 模型尺寸（默认 small；测速度可试 base / distil-small.en）
"""

import os
import pathlib
import tempfile

from fastapi import FastAPI, File, Form, UploadFile
from faster_whisper import WhisperModel

MODEL_SIZE = os.environ.get("ASR_MODEL", "small")

app = FastAPI()
_model = None


def get_model():
    global _model
    if _model is None:
        _model = WhisperModel(
            MODEL_SIZE,
            device="cpu",
            compute_type="int8",
            download_root="/data",
        )
    return _model


@app.on_event("startup")
def preload():
    get_model()


@app.get("/health")
def health():
    return {"ok": True, "loaded": _model is not None, "model": MODEL_SIZE}


@app.post("/asr")
async def asr(
    file: UploadFile = File(...),
    language: str = Form("zh"),
    initial_prompt: str = Form(""),
):
    suffix = pathlib.Path(file.filename or "a.wav").suffix or ".wav"
    data = await file.read()
    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as f:
        f.write(data)
        path = f.name
    try:
        # condition_on_previous_text=False：断句之间不互相"提词"，
        # 否则上一句的猜测会被带进下一句，同传里表现为越译越离谱。
        #
        # initial_prompt 由调用方按语言决定：中文方向给一条"机械加工车间"的
        # 领域提示，能把 件/建、图纸/突指 这类同音字拉回来；英文方向必须留空，
        # 否则会被硬拽成中文（这是 ERP 那个容器踩过的坑）。
        segments, info = get_model().transcribe(
            path,
            language=None if language in ("auto", "") else language,
            vad_filter=True,
            beam_size=1,
            condition_on_previous_text=False,
            without_timestamps=True,
            initial_prompt=initial_prompt or None,
        )
        text = "".join(s.text for s in segments).strip()
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
    return {"text": text, "language": info.language, "duration": round(info.duration, 2)}
