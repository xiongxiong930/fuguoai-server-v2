"""小程序按角色切换音色（对话音色选择）。

背景：全局默认已切阿里云（router.default=aliyun，longanqin_v3）。本端点让小程序
「选角色 → 选音色」后，把音色写进设备级 agent-config overlay，下一轮对话生效；
可选同时套用某角色预设的人格（prompt/wakeup_words/tone/dialect），但**不覆盖**为
预设自带的 EdgeTTS 音色——音色一律用本端点指定的阿里云音色。

零侵入：由 fuguoai_core.api.registry 自动发现挂载；不改既有 preset/apply、agent-config
PUT、connection、router；复用 get_agent_config_store().put_config + _trigger_hot_reload。

端点（用户态守卫 api_guard + 设备归属校验）：
- GET  /api/v1/voice/options              列出可选音色（阿里云白名单 + 当前默认）
- POST /api/v1/voice/select                body {device_id, voice, preset_id?}
                                            → 写设备音色(+可选人格)，触发热切
"""
import json
import logging
import sqlite3

from aiohttp import web

from fuguoai_core.api.registry import register_routes
from fuguoai_core.guards import api_guard
from fuguoai_core.device_access import DeviceBindingStore
from fuguoai_core.utils.util import normalize_device_id
from fuguoai_core.utils.agent_config_store import get_agent_config_store
from fuguoai_core.utils.family_access_store import get_family_access_store

TAG = "voice_routes"
logger = logging.getLogger(TAG)

# 阿里云音色白名单：唯一真源在 utils/aliyun_voices.py（2026-12-10 实测 25 个）。
# 这里保留别名仅为兼容既有引用；无权限的 longhuohuo_v3 / longchuanshu_v3 不列。
try:
    from fuguoai_core.utils.aliyun_voices import VOICES as _ALIYUN_VOICES
except Exception:  # noqa: BLE001
    _ALIYUN_VOICES = {"longanqin_v3": "琴琴·温柔女声"}
_DEFAULT_VOICE = "longanqin_v3"


def _dumps(o):
    return json.dumps(o, ensure_ascii=False)


def _add_cors(resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return resp


def _err(status, message):
    return _add_cors(web.json_response({"ok": False, "error": message}, status=status, dumps=_dumps))


def _user_id(user):
    return (user or {}).get("user_id") or (user or {}).get("openid")


def _can_access(device_id, user, permission="read"):
    """按设备 owner 或家庭授权判断权限。"""
    return get_family_access_store().can_access(
        DeviceBindingStore(), _user_id(user), device_id, permission
    )


def _owned(device_id, user):
    """兼容旧调用：写权限。"""
    return _can_access(device_id, user, "write")


def _trigger_hot_reload(device_id):
    """写库后尝试让在线连接热切音色；新音色为字符串、provider 不变则原地生效。"""
    from fuguoai_core.api.agent_config_routes import _trigger_hot_reload as _hot

    try:
        return _hot(device_id)
    except Exception as e:
        logger.warning(f"[voice] 热切触发失败（配置仍已保存）device={device_id}: {e}")
        return {"hot_reload": False, "reconnect_required": False, "detail": str(e)[:120]}


async def handle_options(request):
    return _add_cors(web.Response(status=204))


async def handle_get_options(request):
    """返回可选服务商 + 音色目录（读运行时配置真值）。

    小程序据此渲染服务商/音色下拉，不再写死本地音色表。
    - 不带参数：返回当前**生效**服务商及其音色（兼容旧行为）
    - ?provider=TencentTTS：返回指定服务商的音色（用于服务商切换联动）
    可带 ?device_id= 返回该设备的生效音色（仅当设备 provider 与当前查询一致时）。
    """
    user = api_guard(request)
    if isinstance(user, web.Response):
        return _add_cors(user)

    from fuguoai_core.utils import tts_truth

    cfg = tts_truth.runtime_config()
    query = getattr(request, "query", {}) or {}
    device_id = normalize_device_id(query.get("device_id", ""))
    # 多用户隔离 v1：device_id 只用于本人设备；陌生设备直接忽略，不泄露其音色配置。
    if device_id and not _can_access(device_id, user, "read"):
        device_id = ""
    wanted = str(query.get("provider") or "").strip()

    # 可选服务商目录（真值：配置里存在的三家可出声后端）
    providers = tts_truth.selectable_providers(cfg)
    provider_ids = [p["id"] for p in providers]

    # 设备级覆盖（若有）：读设备 overlay 的 provider/voice
    ov_provider, ov_voice = "", ""
    if device_id:
        try:
            row = get_agent_config_store().get_config(device_id) or {}
            ov_provider = str(row.get("tts_provider") or "")
            ov_voice = row.get("voice") or ""
        except Exception:
            pass

    effective = tts_truth.effective_provider(cfg, ov_provider)
    if wanted:
        wanted_key = tts_truth._provider_key(wanted)
        if provider_ids and wanted_key not in provider_ids:
            return _err(400, f"provider 不在可选列表: {provider_ids}")
        provider = wanted_key
    else:
        provider = effective

    voices = tts_truth.provider_voices(provider, cfg)
    # 设备音色只在「设备实际用的就是本次查询的服务商」时作为默认值，
    # 否则拿阿里云音色当腾讯默认会串味。
    device_voice = ov_voice if (ov_provider and tts_truth._provider_key(ov_provider) == provider) else ""
    default_voice = tts_truth.effective_voice(cfg, provider, device_voice)

    # default 必须是音色列表里的一项；否则用列表首个。
    # 无可用音色时回落静态阿里云表（兼容旧行为，兜底有声）。
    voice_ids = [v[0] for v in voices]
    if not voice_ids:
        voices = [(k, v) for k, v in _ALIYUN_VOICES.items()]
        default_voice = _DEFAULT_VOICE
    elif default_voice is None or str(default_voice) not in voice_ids:
        default_voice = voice_ids[0]
    else:
        default_voice = str(default_voice)

    return _add_cors(web.json_response({
        "ok": True,
        "provider": provider,
        "effective_provider": effective,
        "default": default_voice,
        "device_voice": str(device_voice) if device_voice else None,
        "voices": [{"id": k, "label": v} for k, v in voices],
        "providers": [
            {"id": p["id"], "name": p["name"], "default_voice": p["default_voice"],
             "voice_count": len(p["voices"])}
            for p in providers
        ],
        "source": "runtime_config" if cfg else "fallback_static",
    }, dumps=_dumps))


async def handle_select(request):
    user = api_guard(request)
    if isinstance(user, web.Response):
        return _add_cors(user)
    try:
        body = await request.json()
    except Exception:
        return _err(400, "invalid JSON body")
    if not isinstance(body, dict):
        return _err(400, "body must be a JSON object")

    device_id = normalize_device_id(body.get("device_id"))
    if not device_id:
        return _err(400, "missing device_id")
    if not _owned(device_id, user):
        return _err(403, "无权限操作该设备")

    from fuguoai_core.utils import tts_truth

    cfg = tts_truth.runtime_config()
    # provider 由小程序从 /voice/options 带来；缺省时走真值生效 provider。
    provider = tts_truth.effective_provider(cfg, str(body.get("tts_provider") or ""))
    # 与 /voice/options 的 providers 目录保持一致：只放行真值里确实可出声的服务商。
    # 旧 supported_providers() 会把配置模板里没密钥的一堆厂商也算进去 → 静音。
    selectable = tts_truth.selectable_providers(cfg)
    supported = [p["id"] for p in selectable]
    if supported and provider not in supported:
        return _err(400, f"tts_provider 不在可选列表: {supported}")

    voices = dict(tts_truth.provider_voices(provider, cfg))
    voice_ids = list(voices.keys())
    voice = str(body.get("voice") or "").strip()
    if not voice:
        voice = str(body.get("default") or _DEFAULT_VOICE).strip()
    if voice_ids and voice not in voice_ids:
        return _err(400, f"voice 不在 {provider} 可选列表: {voice_ids}")

    fields = {"tts_provider": provider, "voice": voice}
    preset_id = (body.get("preset_id") or "").strip()
    if preset_id:
        # 套用角色人格，但剔除预设自带的 EdgeTTS provider/voice/speed/volume，
        # 音色与语音参数一律以本端点为准，避免 Edge voice 覆盖阿里云音色。
        try:
            from fuguoai_core.utils.preset_store import preset_config

            preset_cfg = preset_config(preset_id) or {}
        except Exception as e:
            return _err(400, f"preset 读取失败: {str(e)[:120]}")
        if not preset_cfg:
            return _err(404, f"预设不存在: {preset_id}")
        for k in ("wakeup_words", "prompt", "tone", "dialect"):
            if preset_cfg.get(k):
                fields[k] = preset_cfg[k]
        fields["active_preset"] = preset_id
    else:
        fields["active_preset"] = None

    try:
        row = get_agent_config_store().put_config(device_id, fields, user_id=_user_id(user))
    except sqlite3.Error as e:
        logger.error(f"[voice] 写库失败 device={device_id}: {e}")
        return _err(500, "音色配置写入失败")

    hot = _trigger_hot_reload(device_id)
    return _add_cors(web.json_response({
        "ok": True,
        "device_id": device_id,
        "tts_provider": provider,
        "voice": voice,
        "voice_label": voices.get(voice, voice),
        "preset_id": preset_id or None,
        "applied": fields,
        "hot_reload": hot.get("hot_reload", False),
        "reconnect_required": hot.get("reconnect_required", False),
        "updated_at": row.get("updated_at"),
    }, dumps=_dumps))


@register_routes
def register(app):
    app.router.add_get("/api/v1/voice/options", handle_get_options)
    app.router.add_post("/api/v1/voice/select", handle_select)
    app.router.add_options("/api/v1/voice/options", handle_options)
    app.router.add_options("/api/v1/voice/select", handle_options)
