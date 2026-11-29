# -*- coding: utf-8 -*-
"""中继侧翻译流水线：一段 PCM → ASR → 机器翻译 → TTS → 16 kHz PCM。

三段都刻意留在中继（而不是设备）：
- 设备只有一个麦克风一个喇叭，算力留给音频路径；
- 换模型/换音色只动这一处，设备固件不用重刷；
- 首包延迟才是交互延迟，模型可以随时换更快的。

实测（168 / DGX Spark GB10，CPU）：
    ASR  faster-whisper base int8   ~400 ms / 3.4 s 音频
    MT   Qwen3.8-Flash-Next         ~330 ms 整句（首字 60 ms）
    TTS  piper en_US-lessac-medium  ~70 ms / 2.9 s 语音
所以"说完 → 听到译文"的模型侧开销约 0.8 s。
"""

import io
import json
import os
import queue
import struct
import threading
import time
import urllib.request

import av

SR = 16000
FRAME_MS = 40
FRAME_BYTES = SR * 2 * FRAME_MS // 1000  # 1280 B = 40 ms 单声道 s16le

# 换模型只改环境变量，不动代码。线上用 small（8902）：同一批车间口语，small 的
# 字错率 8.9%，base 19% 左右，代价是 6 s 音频多花约 0.8 s，值得。
# 8901 仍留着 base，做速度和退化对照。
ASR_URL = os.environ.get("MOSAICO_ASR_URL", "http://127.0.0.1:8902/asr")
MT_URL = "http://127.0.0.1:8888/v1/chat/completions"
MT_MODEL = "Qwen3.8-Flash-Next"

VOICE_DIR = "/home/bona/relay/voices"
VOICES = {
    "en": "en_US-lessac-medium",
    "zh": "zh_CN-huayan-medium",
}
LANG_NAME = {"zh": "Simplified Chinese", "en": "English", "ja": "Japanese"}

# 领域提示词：只给中文方向用。whisper 的 initial_prompt 本质是"风格样例"，
# 给几句同风格的话比给一串名词管用得多——实测单给名词表时"件的交期"仍会听成
# "建的交期"，换成整句样例后连"是"被听成"试"这种毛病也住了。
# 英文方向必须留空，否则会把英文硬拽成中文（ERP 那个容器踩过的坑）。
#
# 2026-11-28 实测（6 句车间口语、按真机电平加噪、字错率）：
#     base  + 旧提示词(77字)  19.3%      small + 旧提示词  17.1%
#     base  + 本提示词(144字) 19.2%      small + 本提示词   8.9%
# 结论：小模型才吃得出领域词的好处，base 基本不敏感。同音字错的都是**词**：
# 铣床→洗成、进给→经济、螺纹孔→罗文宏、质检→至简、垫片→电片、生产会→身场会，
# 所以提示词必须把这些词写进去。代价是长了，但纯噪声输入两种尺寸都返回空，
# 没有出现"把提示词背出来"的幻觉。
ASR_PROMPT = {
    "zh": (
        "车间里的机床有龙门铣、铣床、车床、磨床、钻床和加工中心。"
        "主轴转速、进给量、切削参数按工艺卡设定。"
        "刀片磨损了就换刀，夹具和卡盘要先找正。"
        "螺纹孔、螺栓、螺母和垫片的尺寸看图纸公差，差几丝就得返工。"
        "加工完送到质检，检验合格再入库发货。"
        "这批件的图号件号写在工艺卡上，交期是下周五，客户下午来验货。"
    ),
}

# 同传的口径：短句、口语、宁可直译也不要加解释。
# 最后一句是容错：ASR 必然带同音字错误（是/试、供/工），让模型按语义纠回来，
# 而不是照着错字硬译成荒谬的英文。
MT_SYSTEM = (
    "You are a professional simultaneous interpreter on a factory floor. "
    "Translate the user's text from {src} to {dst}. "
    "Output ONLY the translation — no quotes, no pinyin, no notes, no explanations. "
    "Keep technical identifiers (drawing numbers, part numbers, standards, brand names) "
    "unchanged. Write spoken, concise sentences suitable for text-to-speech. "
    "The text comes from speech recognition and may contain homophone errors; "
    "translate the intended meaning, never a nonsensical literal reading."
)


# ---------------------------------------------------------------- 工具

def s16_bytes(frame):
    """取一帧 s16 PCM 的**有效**字节。

    🔴 不能用 `bytes(frame.planes[0])`：PyAV 的 plane 缓冲按 64 字节对齐，
    fltp→s16 这类转换会多给你一截填充（实测 368 样本的帧取回 416 样本的
    字节，832 而不是 736），填充里是上一块缓冲的残留。

    这个 bug 的后果不是"差几个样本"：拼进下行音频后
      - 每 23 ms 就夹进 2.9 ms 噪声 → 听感是持续的沙沙/嗡嗡；
      - 整段被拉长 24%（3.624 s → 4.482 s）→ 语速拖慢、音调下坠。
    2026-11-29 定位：中文（edge→MP3）明显，英文（piper 直接 s16）几乎看不出来，
    所以之前一直以为是"中文音色不行"。
    """
    need = frame.samples * frame.layout.nb_channels * 2
    return bytes(frame.planes[0])[:need]


def wrap_wav(pcm, sr=SR, channels=1, bits=16):
    return (
        b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVEfmt "
        + struct.pack("<IHHIIHH", 16, 1, channels, sr,
                      sr * channels * bits // 8, channels * bits // 8, bits)
        + b"data" + struct.pack("<I", len(pcm))
    ) + pcm


def pcm_rms(pcm):
    """16 bit 单声道 RMS，用来判静音与兜底过滤空段。"""
    if not pcm:
        return 0.0
    n = len(pcm) // 2
    if n == 0:
        return 0.0
    total = 0
    for (v,) in struct.iter_unpack("<h", pcm[: n * 2]):
        total += v * v
    return (total / n) ** 0.5


def split_frames(pcm):
    """切成 40 ms 帧；末帧补零，保证每帧等长（设备按固定长度播）。"""
    frames = []
    for off in range(0, len(pcm), FRAME_BYTES):
        chunk = pcm[off:off + FRAME_BYTES]
        if len(chunk) < FRAME_BYTES:
            chunk = chunk + b"\x00" * (FRAME_BYTES - len(chunk))
        frames.append(chunk)
    return frames


def resample_to_16k(pcm, src_rate, channels=1):
    """piper 出 22.05 kHz，设备只吃 16 kHz。"""
    if src_rate == SR and channels == 1:
        return pcm
    layout = "mono" if channels == 1 else "stereo"
    frame = av.AudioFrame(format="s16", layout=layout,
                          samples=len(pcm) // 2 // channels)
    frame.sample_rate = src_rate
    frame.planes[0].update(pcm)
    resampler = av.AudioResampler(format="s16", layout="mono", rate=SR)
    out = bytearray()
    for rframe in resampler.resample(frame):
        out.extend(s16_bytes(rframe))
    for rframe in resampler.resample(None):
        out.extend(s16_bytes(rframe))
    return bytes(out)


def mp3_to_pcm16k(mp3):
    """MP3 → 16 kHz 单声道 s16。用 PyAV 自带解码器，不依赖系统 ffmpeg。"""
    resampler = av.AudioResampler(format="s16", layout="mono", rate=SR)
    out = bytearray()
    with av.open(io.BytesIO(mp3), mode="r") as container:
        for frame in container.decode(audio=0):
            for rframe in resampler.resample(frame):
                out.extend(s16_bytes(rframe))
        for rframe in resampler.resample(None):
            out.extend(s16_bytes(rframe))
    return bytes(out)


# ---------------------------------------------------------------- ASR

class AsrClient:
    def __init__(self, url=ASR_URL):
        self.url = url
        # whisper 对普通话经常输出繁体（"這個間的交期"）。翻译不在乎，但屏显在乎，
        # 所以统一转简体。t2s 是纯映射表，一句话不到 1 ms。
        self._t2s = None

    def _simplify(self, text):
        if self._t2s is None:
            try:
                from opencc import OpenCC

                self._t2s = OpenCC("t2s")
            except Exception:
                self._t2s = False
        return self._t2s.convert(text) if self._t2s else text

    def transcribe(self, pcm, lang_hint="auto", prompt="", hint="", prompt_lang="zh"):
        """lang_hint='auto' 时由服务端先用 tiny 判语言，再用 small 显式转写。

        hint 只在判定置信度太低（极短句/噪声）时兜底，一般填上一句的语言。
        """
        t0 = time.monotonic()
        boundary = "----mosaicoasr"
        head = (
            f'--{boundary}\r\nContent-Disposition: form-data; name="language"\r\n\r\n'
            f'{lang_hint}\r\n'
            + (f'--{boundary}\r\nContent-Disposition: form-data; '
               f'name="initial_prompt"\r\n\r\n{prompt}\r\n' if prompt else "")
            + f'--{boundary}\r\nContent-Disposition: form-data; '
              f'name="prompt_lang"\r\n\r\n{prompt_lang}\r\n'
            + (f'--{boundary}\r\nContent-Disposition: form-data; '
               f'name="hint"\r\n\r\n{hint}\r\n' if hint else "")
            + f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
              f'filename="a.wav"\r\nContent-Type: audio/wav\r\n\r\n'
        ).encode()
        body = head + wrap_wav(pcm) + f"\r\n--{boundary}--\r\n".encode()
        req = urllib.request.Request(
            self.url, data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read())
        ms = (time.monotonic() - t0) * 1000
        text = (data.get("text") or "").strip()
        lang = data.get("language") or lang_hint
        if lang == "zh" and text:
            text = self._simplify(text)
        return {
            "text": text,
            "lang": lang,
            "detected": data.get("detected", ""),
            "prob": data.get("prob", 1.0),
            "detect_ms": data.get("detect_ms", 0.0),
            "duration": data.get("duration", 0.0),
            # 幻觉护栏：服务端判这段是背稿/噪声时会清空 text 并给出原因。
            # 这里原样带上去，让中继的段日志能解释"为什么这句没播"。
            "dropped": data.get("dropped", ""),
            "no_speech": data.get("no_speech", 0.0),
            "ms": ms,
        }


# ---------------------------------------------------------------- MT

class Translator:
    def __init__(self, url=MT_URL, model=MT_MODEL):
        self.url = url
        self.model = model

    def translate(self, text, src_lang, dst_lang):
        body = {
            "model": self.model,
            "messages": [
                {"role": "system",
                 "content": MT_SYSTEM.format(src=LANG_NAME.get(src_lang, src_lang),
                                             dst=LANG_NAME.get(dst_lang, dst_lang))},
                {"role": "user", "content": text},
            ],
            "temperature": 0,
            "max_tokens": 256,
            "stream": False,
            # 顶层 enable_thinking 会被忽略，必须塞进 chat_template_kwargs
            "chat_template_kwargs": {"enable_thinking": False},
        }
        req = urllib.request.Request(
            self.url, data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
        )
        t0 = time.monotonic()
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read())
        ms = (time.monotonic() - t0) * 1000
        out = data["choices"][0]["message"]["content"].strip().strip('"').strip()
        return {"text": out, "ms": ms}


# ---------------------------------------------------------------- TTS

class FrameSplitter:
    """把任意长度的 PCM 攒成 40 ms 定长帧。

    流式 TTS 吐出来的块边界跟 40 ms 帧不对齐，必须留尾巴。
    最后不足一帧的补零——设备按定长帧播，短帧会被当成半帧丢。
    """

    def __init__(self):
        self.buf = bytearray()

    def feed(self, chunk):
        self.buf.extend(chunk)
        out = []
        while len(self.buf) >= FRAME_BYTES:
            out.append(bytes(self.buf[:FRAME_BYTES]))
            del self.buf[:FRAME_BYTES]
        return out

    def flush(self):
        if not self.buf:
            return []
        out = [bytes(self.buf) + b"\x00" * (FRAME_BYTES - len(self.buf))]
        self.buf.clear()
        return out


class TtsEngine:
    """TTS：英文走 piper（快、离线、可懂），中文走 edge-tts（质量好但不稳）。

    piper 的中文音色 zh_CN-huayan-medium 实测不可用：把"交货日期"读成
    "叫货日器"，回灌 ASR 就对不上。英文音色 en_US-lessac-medium 反过来很好，
    回灌 ASR 一字不差。所以这里按语言选后端，而不是一刀切。

    2026-11-29 补：中文不改引擎，改"边合成边下发"。
    edge 的 1.1~1.5 s 是**微软侧连接握手**的固定成本，跟文本长短无关
    （2.5 s 音频 1479 ms、4 s 音频 1378 ms），换本地引擎反而更差：
    MeloTTS fp32 只要 452 ms，但术语读音不合格（螺纹孔→磨损孔、转速→转锁、
    垫片→银片，回灌 ASR 的 CER 20.1% vs edge 11.1%）。
    但它是**固定成本不是固定延迟**——首块 MP3 782 ms 就到，首帧 PCM 785 ms，
    而等全部收完再解码要 1156~1470 ms。所以增量解码能白捡 400~680 ms。
    """

    # 中文用哪个后端；edge 失败会自动退回 piper（离线兜底）
    ZH_BACKEND = "edge"
    EDGE_VOICES = {"zh": "zh-CN-XiaoxiaoNeural", "en": "en-US-AriaNeural"}

    def __init__(self, voice_dir=VOICE_DIR):
        self.voice_dir = voice_dir
        self._voices = {}
        self._lock = threading.Lock()

    def _voice(self, lang):
        with self._lock:
            voice = self._voices.get(lang)
            if voice is None:
                name = VOICES.get(lang)
                if not name:
                    raise ValueError(f"no piper voice for language {lang!r}")
                # 延迟导入：只做 ASR/MT 的脚本（评测、单测）不该被迫装 piper
                from piper import PiperVoice

                voice = PiperVoice.load(f"{self.voice_dir}/{name}.onnx")
                self._voices[lang] = voice
            return voice

    def _piper(self, text, lang):
        voice = self._voice(lang)
        pcm = bytearray()
        rate = SR
        for chunk in voice.synthesize(text):
            pcm.extend(chunk.audio_int16_bytes)
            rate = chunk.sample_rate
        return resample_to_16k(bytes(pcm), rate)

    def _piper_stream(self, text, lang):
        """piper 本来就是分块合成的，逐块重采样直接吐，天然流式。"""
        voice = self._voice(lang)
        resampler = None
        for chunk in voice.synthesize(text):
            raw = chunk.audio_int16_bytes
            if not raw:
                continue
            if resampler is None:
                resampler = av.AudioResampler(format="s16", layout="mono", rate=SR)
            frame = av.AudioFrame(format="s16", layout="mono", samples=len(raw) // 2)
            frame.sample_rate = chunk.sample_rate
            frame.planes[0].update(raw)
            for rframe in resampler.resample(frame):
                out = s16_bytes(rframe)
                if out:
                    yield out
        if resampler is not None:
            for rframe in resampler.resample(None):
                out = s16_bytes(rframe)
                if out:
                    yield out

    def _edge(self, text, lang):
        import asyncio

        import edge_tts

        voice = self.EDGE_VOICES.get(lang, self.EDGE_VOICES["en"])

        async def run():
            buf = bytearray()
            async for chunk in edge_tts.Communicate(text, voice).stream():
                if chunk["type"] == "audio":
                    buf.extend(chunk["data"])
            return bytes(buf)

        return mp3_to_pcm16k(asyncio.run(run()))

    def _edge_stream(self, text, lang):
        """边收 MP3 边解码：第一帧 PCM 在 785 ms 就出来，不用等 1.4 s。

        edge_tts 是 async 库，而调用方是同步的句子线程，所以开一个 daemon 线程
        自己跑一个事件循环收流，主线程这边增量解码。队列不设上限，万一生成器
        被提前关掉，生产者线程也不会卡在 put 上变成僵尸。
        """
        import asyncio

        import edge_tts

        voice = self.EDGE_VOICES.get(lang, self.EDGE_VOICES["en"])
        q = queue.Queue()  # 不设上限：生成器被提前关掉时生产者不能卡死
        sentinel = object()

        def producer():
            async def pump():
                async for chunk in edge_tts.Communicate(text, voice).stream():
                    if chunk["type"] == "audio":
                        q.put(chunk["data"])

            try:
                asyncio.run(pump())
            except Exception as exc:  # 交给消费方决定要不要兜底
                q.put(exc)
            q.put(sentinel)

        threading.Thread(target=producer, daemon=True).start()

        codec = av.CodecContext.create("mp3", "r")
        resampler = av.AudioResampler(format="s16", layout="mono", rate=SR)
        while True:
            item = q.get()
            if item is sentinel:
                break
            if isinstance(item, Exception):
                raise item
            for packet in codec.parse(item):
                for frame in codec.decode(packet):
                    for rframe in resampler.resample(frame):
                        out = s16_bytes(rframe)
                        if out:
                            yield out
        for rframe in resampler.resample(None):
            out = s16_bytes(rframe)
            if out:
                yield out

    def stream(self, text, lang):
        """按块产出 16 kHz 单声道 s16 PCM。首块可用即出声。"""
        if lang == "zh" and self.ZH_BACKEND == "edge":
            got = False
            try:
                for chunk in self._edge_stream(text, lang):
                    got = True
                    yield chunk
                return
            except Exception as exc:
                print(f"edge-tts stream failed ({exc!r})", flush=True)
                if got:
                    # 已经发出去半句了，再拼一段 piper 会重复半句话，宁可就断这里
                    return
                print("falling back to piper", flush=True)
        yield from self._piper_stream(text, lang)

    def synthesize(self, text, lang):
        t0 = time.monotonic()
        pcm = None
        if lang == "zh" and self.ZH_BACKEND == "edge":
            try:
                pcm = self._edge(text, lang)
            except Exception as exc:  # 断网/微软侧抖动：退回本地 piper
                print(f"edge-tts failed ({exc!r}); falling back to piper", flush=True)
        if pcm is None:
            pcm = self._piper(text, lang)
        return {"pcm": pcm, "ms": (time.monotonic() - t0) * 1000,
                "total_ms": (time.monotonic() - t0) * 1000}


# ---------------------------------------------------------------- 编排

class Interpreter:
    """一段 PCM 进来，译文 PCM 出去。

    src_lang 三种取值：
      "zh" / "en"  单向硬定，ASR 不做判定（最快，1103 ms）
      "auto"       双向同传：说中文译英文、说英文译中文，自动切（每句多花约
                   200 ms 做 tiny 语言判定）

    auto 模式下绝不能只靠"粘性语言"省这 200 ms：英文音频一旦被按 zh 转写，
    实测 10.3 s 才出来，而且是乱码。判定是硬约束，宁可慢 0.2 s。
    """

    # 双向模式下的方向表；表里没有的语言落到 self.dst_lang
    PAIR = {"zh": "en", "en": "zh", "ja": "zh"}

    def __init__(self, src_lang="zh", dst_lang="en"):
        if src_lang != "auto" and src_lang == dst_lang:
            raise ValueError("src_lang and dst_lang must differ")
        self.src_lang = src_lang
        self.dst_lang = dst_lang
        self.dual = src_lang == "auto"
        # 上一句的语言：只在判定置信度低时做兜底，不做主判据
        self.last_lang = "zh" if self.dual else src_lang
        self.asr = AsrClient()
        self.mt = Translator()
        self.tts = TtsEngine()

    def run(self, pcm, emit=None, on_audio=None):
        """跑完整条链，返回统计。

        emit(kind, payload)     往设备推事件（asr/mt），MT 一出来就推，不等 TTS
        on_audio(frame_bytes)   流式下发音频帧；不传就退回"整段合成再返回 frames"
        """
        t_start = time.monotonic()
        if self.dual:
            # 双向模式一律挂中文车间提示词：实测挂上后英文音频仍判为 en、
            # 文本一字不差，而中文句能纠回"这批件""螺纹孔""返工"。
            # 服务端看到判定语言不是 zh 会自动丢掉提示词，双保险。
            asr = self.asr.transcribe(pcm, "auto", ASR_PROMPT.get("zh", ""),
                                      hint=self.last_lang, prompt_lang="zh")
        else:
            asr = self.asr.transcribe(pcm, self.src_lang,
                                      ASR_PROMPT.get(self.src_lang, ""))
        src_text = asr["text"]
        if not src_text:
            if emit:
                emit("asr", {"text": "", "ms": round(asr["ms"]), "empty": True,
                             "dropped": asr.get("dropped", ""),
                             "no_speech": asr.get("no_speech", 0.0)})
            return None

        src_lang = self.src_lang if not self.dual else (asr["lang"] or self.last_lang)
        if src_lang == "auto":  # 服务端没判出来（老版本/判定模型缺失）
            src_lang = self.last_lang

        switched = False
        if self.dual:
            if src_lang != self.last_lang:
                switched = True
                print(f"lang switch: {self.last_lang} -> {src_lang} "
                      f"(p={asr.get('prob', 0):.2f}, detect={asr.get('detect_ms', 0):.0f} ms)",
                      flush=True)
            self.last_lang = src_lang
            dst_lang = self.PAIR.get(src_lang, self.dst_lang)
        elif src_lang == self.dst_lang:
            # 单向模式下说反了方向（例如中国人说了英文）：按目标语言照样合成，只要不空转
            dst_lang = "en" if src_lang == "zh" else "zh"
        else:
            dst_lang = self.dst_lang

        if emit:
            emit("asr", {"text": src_text[:120], "ms": round(asr["ms"]),
                         "lang": src_lang, "switched": switched})

        mt = self.mt.translate(src_text, src_lang, dst_lang)
        dst_text = mt["text"]
        if not dst_text:
            if emit:
                emit("mt", {"src": src_text, "dst": "", "ms": round(mt["ms"])})
            return None

        # 字幕在 TTS 之前就推出去：TTS 是整条链里最慢的一段（中文 edge 1.3 s
        # 的固定成本），等它合成完才上屏，用户会觉得"半天没反应"。
        # 先出字再出声，观感差别很大。
        if emit:
            emit("mt", {
                "src": src_text[:120], "dst": dst_text[:120],
                "from": src_lang, "to": dst_lang,
                "asr_ms": round(asr["ms"]), "mt_ms": round(mt["ms"]),
            })

        t_tts0 = time.monotonic()
        frames = None
        pcm_bytes = 0
        first_audio_ms = 0.0
        if on_audio is None:
            tts = self.tts.synthesize(dst_text, dst_lang)
            pcm_bytes = len(tts["pcm"])
            frames = split_frames(tts["pcm"])
        else:
            splitter = FrameSplitter()

            def push(chunk):
                nonlocal pcm_bytes, first_audio_ms
                pcm_bytes += len(chunk)
                for fr in splitter.feed(chunk):
                    if not first_audio_ms:
                        first_audio_ms = (time.monotonic() - t_tts0) * 1000
                    on_audio(fr)

            try:
                for chunk in self.tts.stream(dst_text, dst_lang):
                    push(chunk)
            except Exception as exc:
                print(f"tts stream failed: {exc!r}", flush=True)
            if pcm_bytes == 0:
                # 流式一个字都没出来（断网/微软侧 5xx）：退回整段合成，一句不能哑
                push(self.tts.synthesize(dst_text, dst_lang)["pcm"])
            for fr in splitter.flush():
                on_audio(fr)
        tts_ms = (time.monotonic() - t_tts0) * 1000

        total = (time.monotonic() - t_start) * 1000
        return {
            "src_text": src_text,
            "dst_text": dst_text,
            "src_lang": src_lang,
            "dst_lang": dst_lang,
            "frames": frames,
            "audio_s": pcm_bytes / 2 / SR,
            "asr_ms": asr["ms"],
            "detect_ms": asr.get("detect_ms", 0.0),
            "lang_prob": asr.get("prob", 1.0),
            "switched": switched,
            "mt_ms": mt["ms"],
            "tts_ms": tts_ms,
            "first_audio_ms": first_audio_ms,
            "total_ms": total,
        }
