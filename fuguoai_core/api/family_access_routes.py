"""家庭/成员/设备授权 API（多用户隔离 v1）。

用户态守卫：除 OPTIONS 外全部走 api_guard；owner 才能管理家庭成员与设备授权。
设备 owner 仍以 device_binding.user_id 为准，家庭授权表只扩展访问权限，不改归属。

端点：
- POST   /api/v1/families                      创建家庭
- GET    /api/v1/families                      我加入的家庭
- GET    /api/v1/families/{fid}/members        成员列表
- POST   /api/v1/families/{fid}/members        添加/更新成员
- DELETE /api/v1/families/{fid}/members/{uid}  移除成员
- GET    /api/v1/families/{fid}/devices        授权设备列表
- POST   /api/v1/families/{fid}/devices        授权我的设备给家庭
- DELETE /api/v1/families/{fid}/devices/{did}  取消设备授权
"""
import json
import logging

from aiohttp import web

from fuguoai_core.api.registry import register_routes
from fuguoai_core.device_access import DeviceBindingStore
from fuguoai_core.guards import api_guard
from fuguoai_core.utils.family_access_store import get_family_access_store
from fuguoai_core.utils.util import normalize_device_id

TAG = "family_access_routes"
logger = logging.getLogger(TAG)


def _dumps(o):
    return json.dumps(o, ensure_ascii=False)


def _add_cors(request, resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, DELETE, OPTIONS"
    return resp


def _err(request, status, message):
    return _add_cors(request, web.json_response(
        {"ok": False, "code": status, "message": message}, status=status, dumps=_dumps
    ))


def _ok(request, data, status=200):
    return _add_cors(request, web.json_response(
        {"ok": True, "data": data}, status=status, dumps=_dumps
    ))


def _user_id(user) -> str:
    return str((user or {}).get("user_id") or (user or {}).get("openid") or "").strip()


async def _body(request):
    try:
        payload = await request.json()
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


async def _require_user(request):
    user = api_guard(request)
    if isinstance(user, web.Response):
        return None, _add_cors(request, user)
    uid = _user_id(user)
    if not uid:
        return None, _err(request, 400, "无法确定当前用户")
    return uid, None


async def handle_options(request):
    return _add_cors(request, web.Response(status=204))


async def handle_create(request):
    uid, err = await _require_user(request)
    if err:
        return err
    body = await _body(request)
    name = str(body.get("name") or "").strip()
    try:
        family = get_family_access_store().create_family(uid, name)
    except Exception as e:
        logger.error(f"创建家庭失败 user={uid}: {e}")
        return _err(request, 400, str(e))
    logger.info(f"[审计] 创建家庭: owner={uid} family={family.get('family_id')}")
    return _ok(request, family, status=201)


async def handle_list(request):
    uid, err = await _require_user(request)
    if err:
        return err
    return _ok(request, {"families": get_family_access_store().list_families_for_user(uid)})


def _family_id(request):
    return str(request.match_info.get("family_id") or "").strip()


def _require_owner(uid, family_id):
    store = get_family_access_store()
    if not store.get_family(family_id):
        return "家庭不存在"
    if not store.is_owner(family_id, uid):
        return "只有家庭 owner 可管理"
    return None


async def handle_list_members(request):
    uid, err = await _require_user(request)
    if err:
        return err
    fid = _family_id(request)
    store = get_family_access_store()
    if not store.get_family(fid):
        return _err(request, 404, "家庭不存在")
    if store.role_in_family(fid, uid) not in ("owner", "member", "viewer"):
        return _err(request, 403, "无权限查看该家庭")
    return _ok(request, {"family_id": fid, "members": store.list_members(fid)})


async def handle_add_member(request):
    uid, err = await _require_user(request)
    if err:
        return err
    fid = _family_id(request)
    reason = _require_owner(uid, fid)
    if reason:
        return _err(request, 403 if "owner" in reason else 404, reason)
    body = await _body(request)
    target = str(body.get("user_id") or body.get("openid") or "").strip()
    role = str(body.get("role") or "").strip()
    if not target:
        return _err(request, 400, "缺少 user_id")
    try:
        member = get_family_access_store().add_member(fid, target, role, uid)
    except Exception as e:
        return _err(request, 400, str(e))
    logger.info(f"[审计] 家庭成员变更: family={fid} actor={uid} target={target} role={role}")
    return _ok(request, member)


async def handle_remove_member(request):
    uid, err = await _require_user(request)
    if err:
        return err
    fid = _family_id(request)
    reason = _require_owner(uid, fid)
    if reason:
        return _err(request, 403 if "owner" in reason else 404, reason)
    target = str(request.match_info.get("user_id") or "").strip()
    if not target:
        return _err(request, 400, "缺少 user_id")
    try:
        removed = get_family_access_store().remove_member(fid, target, uid)
    except Exception as e:
        return _err(request, 400, str(e))
    if not removed:
        return _err(request, 404, "成员不存在")
    logger.info(f"[审计] 家庭成员移除: family={fid} actor={uid} target={target}")
    return _ok(request, {"family_id": fid, "user_id": target, "removed": True})


async def handle_list_devices(request):
    uid, err = await _require_user(request)
    if err:
        return err
    fid = _family_id(request)
    store = get_family_access_store()
    if not store.get_family(fid):
        return _err(request, 404, "家庭不存在")
    if store.role_in_family(fid, uid) not in ("owner", "member", "viewer"):
        return _err(request, 403, "无权限查看该家庭")
    return _ok(request, {"family_id": fid, "devices": store.list_devices(fid)})


async def handle_grant_device(request):
    uid, err = await _require_user(request)
    if err:
        return err
    fid = _family_id(request)
    reason = _require_owner(uid, fid)
    if reason:
        return _err(request, 403 if "owner" in reason else 404, reason)
    body = await _body(request)
    raw_did = str(body.get("device_id") or "").strip()
    did = normalize_device_id(raw_did)
    if not did:
        return _err(request, 400, "缺少 device_id")
    binding = DeviceBindingStore()
    owned = None
    for d in binding.list_all():
        if normalize_device_id(d.get("device_id", "")) == did:
            owned = d
            break
    if not owned or owned.get("user_id") != uid:
        return _err(request, 403, "只能授权自己名下的设备")
    try:
        granted = get_family_access_store().grant_device(owned["device_id"], fid, uid)
    except Exception as e:
        return _err(request, 400, str(e))
    logger.info(f"[审计] 家庭设备授权: family={fid} actor={uid} device={owned['device_id']}")
    return _ok(request, granted)


async def handle_revoke_device(request):
    uid, err = await _require_user(request)
    if err:
        return err
    fid = _family_id(request)
    reason = _require_owner(uid, fid)
    if reason:
        return _err(request, 403 if "owner" in reason else 404, reason)
    raw_did = str(request.match_info.get("device_id") or "").strip()
    try:
        removed = get_family_access_store().revoke_device(raw_did, fid, uid)
    except Exception as e:
        return _err(request, 400, str(e))
    if not removed:
        return _err(request, 404, "设备授权不存在")
    logger.info(f"[审计] 家庭设备取消授权: family={fid} actor={uid} device={raw_did}")
    return _ok(request, {"family_id": fid, "device_id": normalize_device_id(raw_did), "removed": True})


@register_routes
def register(app):
    app.router.add_post("/api/v1/families", handle_create)
    app.router.add_get("/api/v1/families", handle_list)
    app.router.add_options("/api/v1/families", handle_options)

    app.router.add_get("/api/v1/families/{family_id}/members", handle_list_members)
    app.router.add_post("/api/v1/families/{family_id}/members", handle_add_member)
    app.router.add_delete("/api/v1/families/{family_id}/members/{user_id}", handle_remove_member)
    app.router.add_options("/api/v1/families/{family_id}/members", handle_options)
    app.router.add_options("/api/v1/families/{family_id}/members/{user_id}", handle_options)

    app.router.add_get("/api/v1/families/{family_id}/devices", handle_list_devices)
    app.router.add_post("/api/v1/families/{family_id}/devices", handle_grant_device)
    app.router.add_delete("/api/v1/families/{family_id}/devices/{device_id}", handle_revoke_device)
    app.router.add_options("/api/v1/families/{family_id}/devices", handle_options)
    app.router.add_options("/api/v1/families/{family_id}/devices/{device_id}", handle_options)
