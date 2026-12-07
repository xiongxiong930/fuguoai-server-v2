"""主动对话引擎 REST（新增路由，HTTP 只扩不删改）。

前缀 /api/v1/devices/{device_id}/proactive
- GET    .../proactive                 读取配置（开关/密度/静默时段/触发源）
- PUT    .../proactive                 更新配置
- POST   .../proactive/trigger         立即触发（调试 / "现在跟我聊"），可带 reason/text 覆盖
- GET    .../proactive/boundary        交互边界状态（active/paused/terminated）
- POST   .../proactive/pause           暂停系统主动（body: duration_seconds? 0=无限，reason?）
- POST   .../proactive/resume          解除暂停
- POST   .../proactive/terminate       关系终止（body: {"confirm":"YES"}）停主动+记忆软挂起，不删
- POST   .../proactive/restore         显式恢复关系（body: {"confirm":"YES"}）记忆原样回退
  ↑ 11-30 指引 5.1「交互退出与关系终止机制」；用户权利，默认 active 不设开关，
    终止须 confirm=YES + 显式 restore（不自动到期）；全程零 token、不删数据。

worker 随 app 启动(on_startup)：订阅 reminder.fired + 起扫描。
事件：proactive.said 经既有 /api/v1/events WS 推送；小程序加 case 即可。

红线合规：全新增路径；不碰 8000 WS；实时推送走 event_bus；下发零固件改动。
"""

import json
import logging

from aiohttp import web

from fuguoai_core.api.registry import register_routes
from fuguoai_core.guards import api_guard
from fuguoai_core.device_access import DeviceBindingStore
from fuguoai_core.utils.util import normalize_device_id
from fuguoai_core.utils.proactive_engine import (
    get_proactive_engine, Candidate, ProactiveStore)

TAG = "proactive_routes"
logger = logging.getLogger(TAG)


def _dumps(o):
    return json.dumps(o, ensure_ascii=False)


def _add_cors(resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "GET, PUT, POST, DELETE, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "content-type, authorization"
    return resp


def _err(status, error, message=None):
    body = {"ok": False, "error": error}
    if message:
        body["message"] = message
    return _add_cors(web.json_response(body, status=status, dumps=_dumps))


def _user_id(user):
    return (user or {}).get("user_id") or (user or {}).get("openid")


def _get_owned_device(binding, uid, raw_device_id):
    did = normalize_device_id(raw_device_id)
    for d in binding.list_all():
        if normalize_device_id(d.get("device_id", "")) == did:
            if d.get("user_id") == uid:
                return d
            return None
    return None


@register_routes
def register(app):
    app.router.add_get("/api/v1/devices/{device_id}/proactive", handle_get)
    app.router.add_put("/api/v1/devices/{device_id}/proactive", handle_put)
    app.router.add_post("/api/v1/devices/{device_id}/proactive/trigger", handle_trigger)
    app.router.add_get("/api/v1/devices/{device_id}/proactive/boundary", handle_boundary_get)
    app.router.add_post("/api/v1/devices/{device_id}/proactive/pause", handle_pause)
    app.router.add_post("/api/v1/devices/{device_id}/proactive/resume", handle_resume)
    app.router.add_post("/api/v1/devices/{device_id}/proactive/terminate", handle_terminate)
    app.router.add_post("/api/v1/devices/{device_id}/proactive/restore", handle_restore)
    for p in ("/api/v1/devices/{device_id}/proactive",
              "/api/v1/devices/{device_id}/proactive/trigger",
              "/api/v1/devices/{device_id}/proactive/boundary",
              "/api/v1/devices/{device_id}/proactive/pause",
              "/api/v1/devices/{device_id}/proactive/resume",
              "/api/v1/devices/{device_id}/proactive/terminate",
              "/api/v1/devices/{device_id}/proactive/restore"):
        app.router.add_options(p, handle_options)
    app.on_startup.append(_start_engine)


async def _start_engine(app):
    try:
        get_proactive_engine().start()
        logger.info("[proactive] 引擎已启动（订阅 reminder.fired + 扫描 worker）")
    except Exception as e:
        logger.warning(f"[proactive] 引擎启动失败: {e}")


async def _require_device(request):
    """鉴权 + 设备归属；返回 (device_id, err_resp)。"""
    user = api_guard(request)
    if isinstance(user, web.Response):
        return None, _add_cors(user)
    uid = _user_id(user)
    raw = request.match_info.get("device_id", "").strip()
    binding = DeviceBindingStore()
    owned = _get_owned_device(binding, uid, raw)
    if not owned:
        return None, _err(404, "未找到该设备或无权限")
    return owned["device_id"], None


async def handle_get(request):
    device_id, err = await _require_device(request)
    if err:
        return err
    cfg = get_proactive_engine().get_config(device_id)
    return _add_cors(web.json_response({"ok": True, "data": cfg}, dumps=_dumps))


async def handle_put(request):
    device_id, err = await _require_device(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:
        return _err(400, "invalid_json")
    if not isinstance(body, dict):
        return _err(400, "invalid_body")
    cfg = get_proactive_engine().set_config(device_id, body)
    return _add_cors(web.json_response({"ok": True, "data": cfg}, dumps=_dumps))


async def handle_trigger(request):
    device_id, err = await _require_device(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:
        body = {}
    reason = (body or {}).get("reason") or "manual"
    text = (body or {}).get("text")
    # 修复：eng 必须在分支外定义。旧写法只在 else 分支赋值，带 text 的强制触发
    # 会在下方 `await eng.fire(...)` 报 UnboundLocalError（500 fire_failed）。
    eng = get_proactive_engine()
    if text:
        cand = Candidate(reason=reason, topic=f"manual:{reason}",
                         score=1.0, text=text)
    else:
        # 无文本覆盖：走引擎评估（取当前最优候选），若无非手动候选则用通用兜底
        cands = eng.evaluate(device_id)
        cand = eng.arbitrate(cands) or Candidate(
            reason="manual", topic="manual", score=1.0,
            text="想和你聊会儿，最近怎么样？")
    try:
        ok = await eng.fire(device_id, cand)
    except Exception as e:
        return _err(500, "fire_failed", str(e))
    return _add_cors(web.json_response(
        {"ok": True, "fired": bool(ok), "trigger": cand.reason}, dumps=_dumps))


async def handle_options(request):
    return _add_cors(web.Response(status=204))


# ── 交互退出 / 关系终止（11-30 指引 5.1） ──

def _boundary_operator(request):
    """操作者身份只用于审计留痕，鉴权已在 _require_device 完成。"""
    try:
        user = api_guard(request)
        if isinstance(user, web.Response):
            return ""
        return str((user or {}).get("user_id") or (user or {}).get("openid") or "")[:80]
    except Exception:
        return ""


async def _json_body(request):
    try:
        body = await request.json()
    except Exception:
        return {}
    return body if isinstance(body, dict) else {}


async def handle_boundary_get(request):
    device_id, err = await _require_device(request)
    if err:
        return err
    from fuguoai_core.utils.interaction_boundary import status
    return _add_cors(web.json_response(
        {"ok": True, "data": status(device_id)}, dumps=_dumps))


async def handle_pause(request):
    device_id, err = await _require_device(request)
    if err:
        return err
    body = await _json_body(request)
    from fuguoai_core.utils.interaction_boundary import pause, MAX_PAUSE_SECONDS
    state = pause(device_id, _boundary_operator(request),
                  body.get("duration_seconds", 0), str(body.get("reason") or "user_request"))
    if state is None:
        return _err(400, "invalid_duration",
                    f"duration_seconds 须为 0~{MAX_PAUSE_SECONDS} 的整数")
    return _add_cors(web.json_response({"ok": True, "data": state}, dumps=_dumps))


async def handle_resume(request):
    device_id, err = await _require_device(request)
    if err:
        return err
    from fuguoai_core.utils.interaction_boundary import resume
    state = resume(device_id, _boundary_operator(request))
    return _add_cors(web.json_response({"ok": True, "data": state}, dumps=_dumps))


async def handle_terminate(request):
    """关系终止：须 {"confirm":"YES"}；停主动 + 家庭记忆软挂起，不删数据。"""
    device_id, err = await _require_device(request)
    if err:
        return err
    body = await _json_body(request)
    if body.get("confirm") != "YES":
        return _err(400, "confirm_required", '请带 {"confirm":"YES"} 确认终止关系')
    from fuguoai_core.utils.interaction_boundary import terminate
    state = terminate(device_id, _boundary_operator(request))
    try:
        get_proactive_engine().note_activity(device_id)  # 停止主动后重置活跃基线
    except Exception:
        pass
    logger.info(f"[boundary] 关系终止 device={device_id} suspended={state.get('suspended_facts')}")
    return _add_cors(web.json_response({"ok": True, "data": state}, dumps=_dumps))


async def handle_restore(request):
    """显式恢复关系：须 {"confirm":"YES"}；记忆原样回退（只动带挂起标记的条目）。"""
    device_id, err = await _require_device(request)
    if err:
        return err
    body = await _json_body(request)
    if body.get("confirm") != "YES":
        return _err(400, "confirm_required", '请带 {"confirm":"YES"} 确认恢复关系')
    from fuguoai_core.utils.interaction_boundary import restore
    state = restore(device_id, _boundary_operator(request))
    logger.info(f"[boundary] 关系恢复 device={device_id} restored={state.get('restored_facts')}")
    return _add_cors(web.json_response({"ok": True, "data": state}, dumps=_dumps))
