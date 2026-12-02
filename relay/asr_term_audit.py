# -*- coding: utf-8 -*-
"""ASR 术语听错审计：造句子 -> 真 ASR -> 逐条比对，吐出"听错清单"。

为什么需要它：
  2026-12-02 给 LANGS["zh"]["prompt"] 补了 24 个术语，以为 ASR 会跟着准，
  实测**一个都没作用**（DeepSeek /v1/tools/asr 无条件忽略 prompt）。
  术语准确率实际全靠 termfix.py 的 TERM_FIX 兜，而那张表只能靠**实测**收词——
  拍脑袋猜同音字必然漏，而且容易猜错方向。所以把"猜"换成这个脚本。

用法（必须在服务器上跑，密钥不出机）：
    cd /opt/mosaico-relay/relay
    ../../venv/bin/python asr_term_audit.py            # 全部
    ../../venv/bin/python asr_term_audit.py 塞规 镗孔   # 只测指定词

流程：跑完看「听错清单」，把每条的错写法加进 termfix.py 的 TERM_FIX，
然后 python3 test_termfix.py 确认没改坏已有的表。

⚠️ 两点必须记住：
  1. edge-tts 合成的是**干净音**，比真人麦克风容易听得多。所以这里报"听错"的，
     真机上一定也错；这里报"对"的，真机**未必**对。审计结果是错率的下限。
  2. 加进 TERM_FIX 之前必须过一遍"车间语境里这串字会不会有别的含义"。
     会，就只能像 ("丝余料","丝余量") 那样用上下文夹住，不能整词替。
"""

import asyncio
import io
import json
import os
import sys
import urllib.request

import av
import edge_tts

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import appconfig  # noqa: E402

appconfig.bootstrap()

import relay_pipeline as rp  # noqa: E402

VOICE = "zh-CN-XiaoxiaoNeural"

# 每句都是车间里会真说的话，且只含目标术语这一个考点。
# 加新术语就往这里加一句——不造句子等于没审计。
CASES = [
    ("紧配", "这个轴承是紧配的，装不进去。"),
    # 同一个词在**句首短短语**里更容易丢（"紧配不行" → "锦配不行"），
    # 这是本次问题的起点，所以单独留一条短句用例。
    ("紧配", "紧配不行，光洁度不够。"),
    ("过盈配合", "过盈配合要加热才能装。"),
    ("间隙配合", "间隙配合太松了，得重做。"),
    ("光洁度", "光洁度不够，得再磨一遍。"),
    ("表面粗糙度", "表面粗糙度要到一点六。"),
    ("盖套", "盖套忘了装，赶紧补上。"),
    ("止转块", "止转块焊歪了，重新点一下。"),
    ("键槽", "键槽宽了两个丝。"),
    ("销孔", "销孔铰一下就能装。"),
    ("沉头孔", "沉头孔太深了，螺栓露头。"),
    ("盲孔", "盲孔里全是铁屑，吹干净。"),
    ("铰孔", "这个孔要铰孔，别直接钻。"),
    ("镗孔", "镗孔留二十丝余量。"),
    ("调质", "这批件要调质处理。"),
    ("发黑", "发黑以后颜色才均匀。"),
    ("镀锌", "螺栓是镀锌的，别弄混。"),
    ("平面度", "平面度超差了，得修一下。"),
    ("垂直度", "垂直度打表看一下。"),
    ("同轴度", "同轴度要求五个丝。"),
    ("圆跳动", "圆跳动超了半个丝。"),
    ("三坐标", "这件送去三坐标测一下。"),
    ("卡尺", "用卡尺量一下外径。"),
    ("千分尺", "千分尺校准了吗。"),
    ("塞规", "拿塞规试一下这个孔。"),
]


def synth(text: str) -> bytes:
    """edge-tts 合成 -> 16 k 单声道 s16 PCM（和上行格式一致）。"""

    async def _go():
        buf = bytearray()
        async for c in edge_tts.Communicate(text, VOICE).stream():
            if c["type"] == "audio":
                buf.extend(c["data"])
        return bytes(buf)

    mp3 = asyncio.run(_go())
    rs = av.AudioResampler(format="s16", layout="mono", rate=16000)
    pcm = bytearray()
    with av.open(io.BytesIO(mp3), mode="r") as c:
        for fr in c.decode(audio=0):
            for rf in rs.resample(fr):
                pcm.extend(bytes(rf.planes[0]))
        for rf in rs.resample(None):
            pcm.extend(bytes(rf.planes[0]))
    return bytes(pcm)


def asr(pcm: bytes) -> str:
    """直接打 ASR 端点，**不带 prompt**——因为线上带不带结果一样。"""
    b = "----mosaicoasr"
    body = (f'--{b}\r\nContent-Disposition: form-data; name="file"; '
            f'filename="a.wav"\r\nContent-Type: audio/wav\r\n\r\n').encode()
    body += rp.wrap_wav(pcm) + f"\r\n--{b}--\r\n".encode()
    headers = {"Content-Type": f"multipart/form-data; boundary={b}"}
    if rp.ASR_KEY:
        headers["Authorization"] = "Bearer " + rp.ASR_KEY
    req = urllib.request.Request(rp.ASR_URL, data=body, headers=headers)
    with urllib.request.urlopen(req, timeout=40) as resp:
        return (json.loads(resp.read()).get("text") or "").strip()


def main() -> int:
    only = set(sys.argv[1:])
    cases = [c for c in CASES if not only or c[0] in only]
    print("provider =", rp.ASR_PROVIDER, "url =", rp.ASR_URL, "cases =", len(cases))

    bad = []
    for term, sent in cases:
        try:
            got = asr(synth(sent))
        except Exception as exc:
            print(f"FAILED {term:8s} {type(exc).__name__}: {str(exc)[:80]}")
            continue
        ok = term in got
        print(f"{'OK  ' if ok else '🔴错'} {term:8s} 说「{sent}」 -> 「{got}」")
        if not ok:
            bad.append((term, got))

    print("\n===== 听错清单（照着往 termfix.TERM_FIX 加）=====")
    if not bad:
        print("(无)")
    for term, got in bad:
        print(f"- {term}  ->  实得「{got}」")
    print(f"\n错率 {len(bad)}/{len(cases)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
