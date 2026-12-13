"""M12 设备智能体配置读写 API。

路由前缀 ``/api/v1/agent-config``，由 ``fuguoai_core.api.registry`` 按
``*_routes.py`` 命名约定**自动发现并挂载**，无需改动 ``http_server`` 既有路由，
对本项目的 HTTP 层零侵入。

所有接口统一经 ``core.guards.api_guard`` 守卫：守卫返回 ``web.Response``（401）时
原样透传，其余情况继续业务处理；每个响应都会补上 CORS 头。

接口清单：
    1. ``GET    /api/v1/agent-config``              列出当前用户可见设备的生效配置
    2. ``GET    /api/v1/agent-config/{device_id}``   读取单台设备的生效配置
    3. ``PUT    /api/v1/agent-config/{device_id}``   写入单台设备的配置覆盖（PATCH 语义）
    4. ``DELETE /api/v1/agent-config/{device_id}``   删除覆盖，回落到全局默认
    5. ``OPTIONS`` 预检（集合与单体两个路径共用同一处理器）

字段说明（PUT 仅校验请求体中出现的字段，未出现的字段不动）：
    ``wakeup_words`` / ``prompt`` / ``tts_provider`` / ``voice`` / ``speed`` /
    ``volume`` / ``tone`` / ``dialect`` / ``device_name``。
    ``speed`` 取值 0.5–2.0，``volume`` 取值 0.0–1.0；``device_name`` 会同时
    落库到设备绑定表。手动编辑即视为偏离预设，``active_preset`` 会被置空。

错误统一返回 ``{"code": int, "message": str}``，校验失败为 422。
"""

import json
import logging
import os
import time

import yaml
from aiohttp import web

from fuguoai_core.api.registry import register_routes
from fuguoai_core.device_access import DeviceBindingStore
from fuguoai_core.guards import api_guard
from fuguoai_core.utils.agent_config_store import get_agent_config_store
from fuguoai_core.utils.family_access_store import get_family_access_store
from fuguoai_core.utils.util import normalize_device_id

TAG = "agent_config_routes"
logger = logging.getLogger(TAG)


def _trigger_hot_reload(device_id: str) -> dict:
    """写库后尝试热切在线连接的设备配置。

    设备离线时返回 reconnect_required=True（下次建连天然读新配置）；在线时调用
    conn.request_config_reload()：同 provider 原地更新音色/语速，provider 变更则
    原地重建 TTS 实例（下一段生效、不掉线）。任何异常都降级为"需重连"，
    绝不影响写库成功的主流程。
    """
    default = {"hot_reload": False, "reconnect_required": True, "detail": "设备离线或热切不可用，下次连接生效"}
    try:
        from fuguoai_core.utils.connection_registry import get_connection_registry
        conn = get_connection_registry().get_connection(device_id)
    except Exception:
        conn = None
    if conn is None:
        return default
    try:
        r = conn.request_config_reload() or {}
        return {
            "hot_reload": bool(r.get("hot_reload")),
            "reconnect_required": bool(r.get("reconnect_required")),
            "detail": r.get("reason", ""),
        }
    except Exception as e:
        default["detail"] = f"热切失败，下次连接生效: {e}"
        return default

_SPEED_MIN, _SPEED_MAX = 0.5, 2.0
_VOL_MIN, _VOL_MAX = 0.0, 1.0
_WAKEUP_MAX = 100
_PROMPT_MAX = 4000

_GLOBAL_CFG_CACHE = {"cfg": None, "ts": 0.0}


def _global_config() -> dict:
    """读取全局 config.yaml，带 5 秒 TTL 缓存；失败返回 {} 且不污染缓存。"""
    now = time.time()
    cached = _GLOBAL_CFG_CACHE.get("cfg")
    if cached is not None and now - _GLOBAL_CFG_CACHE.get("ts", 0.0) < 5:
        return cached
    try:
        from fuguoai_config.config_loader import get_project_dir

        with open(os.path.join(get_project_dir(), "config.yaml"), "r", encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
        _GLOBAL_CFG_CACHE["cfg"] = cfg
        _GLOBAL_CFG_CACHE["ts"] = now
        return cfg
    except Exception as e:
        logger.warning(f"读取全局配置失败: {e}")
        return {}


def _dumps(o):
    return json.dumps(o, ensure_ascii=False)


def _add_cors(request, resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "GET, PUT, DELETE, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "content-type, authorization"
    return resp


def _err(status, message):
    return web.json_response({"code": status, "message": message}, status=status)


def _validate(payload: dict):
    """PATCH 语义：只校验 payload 中出现的字段。返回 (ok, message, cleaned)。"""
    cleaned = {}

    if "wakeup_words" in payload:
        v = payload["wakeup_words"]
        if not isinstance(v, str) or len(v) > _WAKEUP_MAX:
            return False, f"wakeup_words 应为不超过 {_WAKEUP_MAX} 字的字符串", {}
        cleaned["wakeup_words"] = v

    if "prompt" in payload:
        v = payload["prompt"]
        if not isinstance(v, str) or len(v) > _PROMPT_MAX:
            return False, f"prompt 应为不超过 {_PROMPT_MAX} 字的字符串", {}
        cleaned["prompt"] = v

    if "tts_provider" in payload:
        v = payload["tts_provider"]
        if not isinstance(v, str) or not v:
            return False, "tts_provider 不能为空字符串", {}
        # 真值(_config.yaml 合并) ∪ 模板 的 provider 集合；兼容 router 别名。
        # 修复：模板缺 AliyunTTS 曾导致写 AliyunTTS 被 422 拒（音色热切失效）。
        from fuguoai_core.utils import tts_truth

        supported = tts_truth.supported_providers(
            tts_truth.runtime_config(), _global_config()
        )
        if supported and v not in supported:
            return False, f"tts_provider 不在已配置服务商列表: {supported}", {}
        cleaned["tts_provider"] = v

    if "voice" in payload:
        v = payload["voice"]
        if not isinstance(v, str) or not v:
            return False, "voice 不能为空字符串", {}
        cleaned["voice"] = v

    if "speed" in payload:
        try:
            v = float(payload["speed"])
        except (TypeError, ValueError):
            return False, "speed 应为数值", {}
        if not (_SPEED_MIN <= v <= _SPEED_MAX):
            return False, f"speed 应在 {_SPEED_MIN}–{_SPEED_MAX} 之间", {}
        cleaned["speed"] = v

    if "volume" in payload:
        try:
            v = float(payload["volume"])
        except (TypeError, ValueError):
            return False, "volume 应为数值", {}
        if not (_VOL_MIN <= v <= _VOL_MAX):
            return False, f"volume 应在 {_VOL_MIN}–{_VOL_MAX} 之间", {}
        cleaned["volume"] = v

    if "tone" in payload:
        v = payload["tone"]
        cleaned["tone"] = v if isinstance(v, str) else str(v)

    if "dialect" in payload:
        v = payload["dialect"]
        cleaned["dialect"] = v if isinstance(v, str) else str(v)

    if "device_name" in payload:
        v = payload["device_name"]
        if not isinstance(v, str) or not v or len(v) > 50:
            return False, "device_name 应为 1–50 字的非空字符串", {}
        cleaned["device_name"] = v

    return True, "", cleaned


def _effective(device_id) -> dict:
    """设备覆盖值 + 全局默认，合并出该设备的生效配置。"""
    store = get_agent_config_store()
    row = store.get_config(device_id) or {}
    # 读运行时配置真值（config.yaml ⊕ data/.config.yaml），不再直读模板：
    # 模板 selected_module.TTS=TencentTTS/voice=402001 与真实运行的
    # router→aliyun→AliyunTTS.longanqin_v3 不符，曾导致小程序音色全显示错。
    from fuguoai_core.utils import tts_truth

    g = tts_truth.runtime_config() or _global_config()
    provider = tts_truth.effective_provider(g, str(row.get("tts_provider") or ""))
    gv = ((g.get("TTS") or {}).get(provider) or {}) if provider else {}
    speed = row.get("speed")
    volume = row.get("volume")
    return {
        "device_id": device_id,
        "wakeup_words": row.get("wakeup_words"),
        "prompt": row.get("prompt") or g.get("prompt"),
        "tts_provider": provider,
        "voice": row.get("voice") or gv.get("voice"),
        "speed": speed if speed is not None else 1.0,
        "volume": volume if volume is not None else 1.0,
        "tone": row.get("tone"),
        "dialect": row.get("dialect"),
        "active_preset": row.get("active_preset"),
        "updated_at": row.get("updated_at"),
        "has_override": row.get("updated_at") is not None,
    }


def _user_id(user) -> str:
    return (user or {}).get("user_id") or (user or {}).get("openid")


def _accessible_device_id(binding, uid: str, raw_device_id: str, permission: str = "read"):
    """按设备 owner 或家庭授权查可访问设备；找不到返回 None。"""
    return get_family_access_store().accessible_device(binding, uid, raw_device_id, permission)


def _owned_device_id(binding, uid: str, raw_device_id: str):
    """兼容旧测试名：owner 权限（解绑/删除/授权级）。"""
    return _accessible_device_id(binding, uid, raw_device_id, "admin")


async def handle_options(request):
    return _add_cors(request, web.Response(text=""))


async def handle_list(request):
    user = api_guard(request)
    if isinstance(user, web.Response):
        return _add_cors(request, user)

    uid = _user_id(user)
    store = get_agent_config_store()
    binding = DeviceBindingStore()
    _name_map = {d["device_id"]: d.get("device_name") for d in binding.list_all()}
    if uid:
        visible = {
            normalize_device_id(x)
            for x in get_family_access_store().accessible_device_ids(binding, uid, "read")
        }
        rows = [
            r for r in store.list_all_configured()
            if normalize_device_id(r.get("device_id") if isinstance(r, dict) else r) in visible
        ]
    else:
        rows = store.list_all_configured()

    devices = []
    for r in rows:
        did = r.get("device_id") if isinstance(r, dict) else r
        item = _effective(did)
        item["status"] = binding.get_status(did)
        item["device_name"] = _name_map.get(did)
        devices.append(item)

    return _add_cors(request, web.json_response({"ok": True, "devices": devices}, dumps=_dumps))


async def handle_get(request):
    user = api_guard(request)
    if isinstance(user, web.Response):
        return _add_cors(request, user)

    raw_device_id = request.match_info.get("device_id")
    owned_id = _accessible_device_id(DeviceBindingStore(), _user_id(user), raw_device_id, "read")
    if not owned_id:
        return _add_cors(request, _err(404, "未找到该设备或无权限"))
    return _add_cors(request, web.json_response(_effective(normalize_device_id(owned_id)), dumps=_dumps))


async def handle_put(request):
    user = api_guard(request)
    if isinstance(user, web.Response):
        return _add_cors(request, user)

    device_id = normalize_device_id(request.match_info.get("device_id"))

    binding = DeviceBindingStore()
    owned_id = _accessible_device_id(binding, _user_id(user), device_id, "write")
    if not owned_id:
        return _add_cors(request, _err(404, "未找到该设备或无权限"))
    device_id = normalize_device_id(owned_id)

    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        return _add_cors(request, _err(400, "请求体应为 JSON 对象"))

    ok, msg, cleaned = _validate(payload)
    if not ok:
        return _add_cors(request, _err(422, msg))

    # M15：手动编辑即偏离预设
    cleaned["active_preset"] = None

    row = get_agent_config_store().put_config(device_id, cleaned, user_id=_user_id(user))

    # M16：设备名同步回绑定表
    if "device_name" in cleaned:
        DeviceBindingStore().set_device_name(device_id, cleaned["device_name"])

    # 写库后尝试热切在线连接：applied 仅表示"已保存"，是否立即生效看 hot_reload/reconnect_required。
    hot = _trigger_hot_reload(device_id)
    return _add_cors(
        request,
        web.json_response(
            {
                "device_id": device_id,
                "updated_at": row["updated_at"],
                "applied": True,  # 兼容旧前端：表示配置已成功保存
                "saved": True,
                "hot_reload": hot["hot_reload"],
                "reconnect_required": hot["reconnect_required"],
                "detail": hot["detail"],
            },
            dumps=_dumps,
        ),
    )


async def handle_delete(request):
    user = api_guard(request)
    if isinstance(user, web.Response):
        return _add_cors(request, user)

    device_id = normalize_device_id(request.match_info.get("device_id"))

    binding = DeviceBindingStore()
    owned_id = _accessible_device_id(binding, _user_id(user), device_id, "write")
    if not owned_id:
        return _add_cors(request, _err(404, "未找到该设备或无权限"))
    device_id = normalize_device_id(owned_id)

    get_agent_config_store().delete_config(device_id)
    hot = _trigger_hot_reload(device_id)
    return _add_cors(
        request,
        web.json_response(
            {
                "device_id": device_id,
                "restored": "global_default",
                "hot_reload": hot["hot_reload"],
                "reconnect_required": hot["reconnect_required"],
                "detail": hot["detail"],
            },
            dumps=_dumps,
        ),
    )


@register_routes
def register(app):
    app.router.add_get("/api/v1/agent-config", handle_list)
    app.router.add_get("/api/v1/agent-config/{device_id}", handle_get)
    app.router.add_put("/api/v1/agent-config/{device_id}", handle_put)
    app.router.add_delete("/api/v1/agent-config/{device_id}", handle_delete)
    app.router.add_options("/api/v1/agent-config", handle_options)
    app.router.add_options("/api/v1/agent-config/{device_id}", handle_options)
