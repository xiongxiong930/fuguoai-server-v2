"""临时试听端点：用阿里云 CosyVoice SSE 流式音色在真机上试听（admin only）。

设计约束（临时工具，非产品能力）：
- 只新增一个 admin 端点，不改任何现有 provider / router / connection / 配置模板。
- 密钥不进代码、不进 git：从 data/.audition_secret.json 读（由部署时从 sellbot .env
  生成，宿主机挂载目录，容器可读）。文件缺失 → 端点返回 503，零副作用。
- 音色白名单：只有下面 _VOICES 里的阿里云音色可试听，防止把 key 当通用 TTS 代理滥用。
- 推流走既有对话音频通道（start → FIRST opus+字幕 → LAST → stop），与 _speak_via_chat
  同源；不碰 vm-server/对讲，不改设备固件。
- admin token 鉴权（与 admin_devices_routes 同款 FUGUOAI_ADMIN_TOKEN）。

端点：
- GET  /api/v1/admin/tts/audition/voices   列出可试听音色
- POST /api/v1/admin/tts/audition           body {device_id, voice, text} → 真机出声
"""
import asyncio
import base64
import http.client
import json
import logging
import os
import time

from aiohttp import web

from fuguoai_core.api.registry import register_routes

TAG = "tts_audition_routes"
logger = logging.getLogger(TAG)

_SECRET_PATH = "/opt/fuguoai-server/data/.audition_secret.json"

# 阿里云音色：唯一真源在 utils/aliyun_voices.py（2026-12-10 实测 25 个，含方言）。
try:
    from fuguoai_core.utils.aliyun_voices import VOICES as _VOICES
except Exception:  # noqa: BLE001
    _VOICES = {"longanqin_v3": "琴琴·温柔女声（邻里长辈）"}
_DEFAULT_VOICE = "longanqin_v3"
_MODEL = "cosyvoice-v3-flash"
_SAMPLE_RATE = 24000  # 阿里云 SSE 返回的 PCM 采样率


def _is_admin(request):
    token = (os.environ.get("FUGUOAI_ADMIN_TOKEN") or "").strip()
    if not token:
        return False
    auth = request.headers.get("Authorization", "")
    return auth.startswith("Bearer ") and auth[len("Bearer "):].strip() == token


def _cors(resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return resp


def _err(status, msg):
    return _cors(web.json_response({"ok": False, "error": msg}, status=status))


def _load_secret():
    """读 data/.audition_secret.json → {key, workspace, region}；缺文件/字段返回 None。"""
    try:
        with open(_SECRET_PATH, encoding="utf-8") as f:
            d = json.load(f)
        key = (d.get("key") or "").strip()
        ws = (d.get("workspace") or "").strip()
        if not key or not ws:
            return None
        return {"key": key, "workspace": ws, "region": (d.get("region") or "beijing").strip()}
    except Exception as e:
        logger.warning(f"[audition] secret 读取失败: {e}")
        return None


def _synth_aliyun(secret, text, voice):
    """同步：阿里云 SSE 合成 24k/mono/s16le PCM。失败抛异常，绝不静默空音频。

    返回 (pcm_bytes, first_chunk_s, total_s, chunks)。返回前连接已关闭。
    """
    ws = secret["workspace"]
    region = secret["region"]
    host = (f"{ws}.ap-southeast-1.maas.aliyuncs.com" if region == "singapore"
            else f"{ws}.cn-beijing.maas.aliyuncs.com")
    path = "/api/v1/services/audio/tts/SpeechSynthesizer"
    headers = {
        "Authorization": "Bearer " + secret["key"],
        "Content-Type": "application/json",
        "X-DashScope-SSE": "enable",
    }
    payload = {
        "model": _MODEL,
        "input": {"text": text, "voice": voice, "format": "pcm",
                  "sample_rate": _SAMPLE_RATE},
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    t0 = time.monotonic()
    first = None
    chunks = 0
    pcm = bytearray()
    conn = http.client.HTTPSConnection(host, timeout=40)
    try:
        conn.request("POST", path, body=body, headers=headers)
        resp = conn.getresponse()
        if resp.status != 200:
            raise RuntimeError(f"aliyun HTTP {resp.status}: {resp.read()[:200]!r}")
        for raw in resp:
            line = raw.decode("utf-8", errors="replace").strip()
            if not line.startswith("data:"):
                continue
            txt = line[5:].strip()
            if txt in ("", "[DONE]"):
                continue
            try:
                obj = json.loads(txt)
            except Exception:
                continue
            out = obj.get("output") or {}
            audio = (out.get("audio") or {}).get("data")
            if audio:
                try:
                    b = base64.b64decode(audio)
                except Exception:
                    continue
                if b:
                    if first is None:
                        first = time.monotonic() - t0
                    chunks += 1
                    pcm.extend(b)
    finally:
        conn.close()
    if not pcm:
        raise RuntimeError("aliyun 返回空音频")
    return bytes(pcm), first, time.monotonic() - t0, chunks


async def handle_voices(request):
    if not _is_admin(request):
        return _err(403, "admin token required")
    return _cors(web.json_response({
        "ok": True,
        "model": _MODEL,
        "default": _DEFAULT_VOICE,
        "voices": [{"id": k, "label": v} for k, v in _VOICES.items()],
        "secret_ready": _load_secret() is not None,
    }))


async def handle_audition(request):
    if not _is_admin(request):
        return _err(403, "admin token required")
    secret = _load_secret()
    if secret is None:
        return _err(503, "audition secret 未配置（data/.audition_secret.json 缺失）")
    try:
        body = await request.json()
    except Exception:
        return _err(400, "invalid JSON body")
    if not isinstance(body, dict):
        return _err(400, "body must be a JSON object")

    device_id = (body.get("device_id") or "").strip()
    voice = (body.get("voice") or _DEFAULT_VOICE).strip()
    text = (body.get("text") or "").strip()
    if not device_id:
        return _err(400, "missing device_id")
    if not text:
        return _err(400, "missing text")
    if len(text) > 200:
        return _err(400, "text too long (<=200)")
    if voice not in _VOICES:
        return _err(400, f"voice not allowed; pick from {list(_VOICES)}")

    from fuguoai_core.utils.connection_registry import get_connection_registry
    from fuguoai_core.utils.intercom_registry import _get_conn

    reg = get_connection_registry()
    if not reg.is_online(device_id):
        return _err(409, f"device {device_id} 不在线")
    conn = _get_conn(device_id)
    if conn is None:
        return _err(409, f"device {device_id} 无活跃连接")

    # 同步网络合成放线程池，不阻塞事件循环
    try:
        pcm24, first, total, chunks = await asyncio.to_thread(
            _synth_aliyun, secret, text, voice
        )
    except Exception as e:
        logger.warning(f"[audition] 合成失败 voice={voice}: {e}")
        return _err(502, f"aliyun TTS 失败: {str(e)[:200]}")

    # 24k PCM → 设备采样率 → 60ms opus 帧（与 _tts_to_opus_chat 同源）
    try:
        from fuguoai_core.utils.voicemail_player import _resample_pcm
        from fuguoai_core.utils.opus_encoder_utils import OpusEncoderUtils

        sr = int(getattr(conn, "sample_rate", 0) or _SAMPLE_RATE)
        pcm_in = pcm24 if sr == _SAMPLE_RATE else _resample_pcm(pcm24, _SAMPLE_RATE, sr)
        enc = OpusEncoderUtils(sample_rate=sr, channels=1, frame_size_ms=60)
        frames = []
        enc.encode_pcm_to_opus_stream(pcm_in, True, lambda d: frames.append(d))
        if not frames:
            raise RuntimeError("opus 编码空帧")
    except Exception as e:
        logger.warning(f"[audition] opus 编码失败 sr={sr}: {e}")
        return _err(500, f"opus 编码失败: {str(e)[:200]}")

    # 对话通道下发：start → FIRST(opus+字幕) → LAST → stop
    from fuguoai_core.handle.sendAudioHandle import sendAudioMessage, send_tts_message
    from fuguoai_core.providers.tts.dto.dto import SentenceType

    try:
        await send_tts_message(conn, "start")
        await sendAudioMessage(conn, SentenceType.FIRST, frames, text)
        await sendAudioMessage(conn, SentenceType.LAST, [], None)
        await send_tts_message(conn, "stop", None)
    except Exception as e:
        logger.warning(f"[audition] 推流失败 device={device_id}: {e}")
        return _err(500, f"推流失败: {str(e)[:200]}")

    conn.logger.bind(tag="audition").info(
        f"[audition] 真机试听下发 did={device_id} voice={voice} "
        f"first={first:.3f}s total={total:.3f}s chunks={chunks} "
        f"pcm24={len(pcm24)} sr={sr} frames={len(frames)} text={text[:30]}"
    )
    return _cors(web.json_response({
        "ok": True,
        "device_id": device_id,
        "voice": voice,
        "voice_label": _VOICES[voice],
        "text": text,
        "first_chunk_s": round(first, 3) if first else None,
        "total_s": round(total, 3),
        "chunks": chunks,
        "pcm_bytes": len(pcm24),
        "device_sample_rate": sr,
        "opus_frames": len(frames),
        "approx_sec": round(len(pcm24) / (_SAMPLE_RATE * 2), 2),
    }))


async def handle_options(request):
    return _cors(web.Response(status=204))


@register_routes
def register(app):
    app.router.add_get("/api/v1/admin/tts/audition/voices", handle_voices)
    app.router.add_post("/api/v1/admin/tts/audition", handle_audition)
    app.router.add_options("/api/v1/admin/tts/audition", handle_options)
    app.router.add_options("/api/v1/admin/tts/audition/voices", handle_options)
