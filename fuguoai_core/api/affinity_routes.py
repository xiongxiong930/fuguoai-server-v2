# -*- coding: utf-8 -*-
"""设备归属固定路由 HTTP 端点（双活分流控制面）。

由 api.registry 自动发现挂载。鉴权复用 node-sync 令牌
（FUGUOAI_NODE_SYNC_TOKEN / FUGUOAI_ADMIN_TOKEN）。

- GET  /api/v1/affinity/status[?device_id=]   开关/节点容量/指定设备归属
- GET  /api/v1/affinity/{device_id}            查询单设备归属
- POST /api/v1/affinity/{device_id}/assign     分配归属（幂等，已有则不变）
- POST /api/v1/affinity/{device_id}/touch      在线续期
- POST /api/v1/affinity/{device_id}/release    解绑（迁移/故障）
- GET  /api/v1/affinity/{device_id}/ws-url     设备应连的 WS 地址（供入口/OTA）
"""
import asyncio
import json
import os

from aiohttp import web

from fuguoai_core.api.registry import register_routes
from fuguoai_core.utils import device_affinity as aff

_TOKEN = (
    os.environ.get("FUGUOAI_NODE_SYNC_TOKEN")
    or os.environ.get("FUGUOAI_ADMIN_TOKEN")
    or ""
).strip()


def _dumps(o):
    return json.dumps(o, ensure_ascii=False, default=str)


def _guard(request) -> web.Response | None:
    if not _TOKEN:
        return web.json_response(
            {"ok": False, "message": "affinity token not configured"}, status=503,
            dumps=_dumps,
        )
    auth = request.headers.get("Authorization", "")
    supplied = auth[7:].strip() if auth.startswith("Bearer ") else request.headers.get(
        "X-Node-Sync-Token", ""
    ).strip()
    import hmac
    if hmac.compare_digest(supplied, _TOKEN):
        return None
    return web.json_response({"ok": False, "message": "unauthorized"}, status=401,
                             dumps=_dumps)


def _run(fn, *args):
    return asyncio.get_running_loop().run_in_executor(None, fn, *args)


async def h_status(request):
    d = _guard(request)
    if d:
        return d
    did = (request.rel_url.query.get("device_id") or "").strip() or None
    return web.json_response({"ok": True, "data": await _run(aff.status, did)}, dumps=_dumps)


async def h_get(request):
    d = _guard(request)
    if d:
        return d
    did = request.match_info["device_id"]
    return web.json_response({
        "ok": True,
        "data": {"device_id": did, "node_id": await _run(aff.resolve, did)},
    }, dumps=_dumps)


async def h_assign(request):
    d = _guard(request)
    if d:
        return d
    did = request.match_info["device_id"]
    try:
        body = await request.json()
    except Exception:
        body = {}
    reason = str((body or {}).get("reason") or "manual_assign")
    node = await _run(aff.assign, did, reason)
    return web.json_response({
        "ok": node is not None,
        "data": {"device_id": did, "node": node},
    }, dumps=_dumps)


async def h_touch(request):
    d = _guard(request)
    if d:
        return d
    did = request.match_info["device_id"]
    ok = await _run(aff.touch, did)
    return web.json_response({"ok": ok, "data": {"device_id": did}}, dumps=_dumps)


async def h_release(request):
    d = _guard(request)
    if d:
        return d
    did = request.match_info["device_id"]
    ok = await _run(aff.release, did, "api_release")
    return web.json_response({"ok": ok, "data": {"device_id": did}}, dumps=_dumps)


async def h_ws_url(request):
    d = _guard(request)
    if d:
        return d
    did = request.match_info["device_id"]
    url = await _run(aff.ws_url_for, did)
    return web.json_response({
        "ok": True,
        "data": {"device_id": did, "ws_url": url},
    }, dumps=_dumps)


@register_routes
def register(app):
    app.add_routes([
        web.get("/api/v1/affinity/status", h_status),
        web.get("/api/v1/affinity/{device_id}", h_get),
        web.post("/api/v1/affinity/{device_id}/assign", h_assign),
        web.post("/api/v1/affinity/{device_id}/touch", h_touch),
        web.post("/api/v1/affinity/{device_id}/release", h_release),
        web.get("/api/v1/affinity/{device_id}/ws-url", h_ws_url),
    ])
