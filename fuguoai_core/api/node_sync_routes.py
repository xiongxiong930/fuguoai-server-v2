# -*- coding: utf-8 -*-
"""双活节点增量同步 HTTP 端点。

由 fuguoai_core.api.registry 自动发现挂载：

- GET  /api/v1/node-sync/status               本节点身份与待同步变更数
- GET  /api/v1/node-sync/changes?since=&limit=&exclude_node=
- POST /api/v1/node-sync/changes              应用对端变更（LWW 冲突裁决）
- GET  /api/v1/node-sync/cursor?peer_node=    读取本节点对某对端的同步游标
- POST /api/v1/node-sync/cursor               写入同步游标

鉴权：优先 FUGUOAI_NODE_SYNC_TOKEN，未配置时回退 FUGUOAI_ADMIN_TOKEN；
两者都没有则 fail-closed 返回 503。请求头支持
``Authorization: Bearer <token>`` 或 ``X-Node-Sync-Token: <token>``。
"""
import asyncio
import hmac
import json
import logging
import os

from aiohttp import web

from fuguoai_core.api.registry import register_routes
from fuguoai_core.utils.node_sync_store import get_node_sync_store

TAG = "node_sync_routes"
logger = logging.getLogger(TAG)

_TOKEN = (
    os.environ.get("FUGUOAI_NODE_SYNC_TOKEN")
    or os.environ.get("FUGUOAI_ADMIN_TOKEN")
    or ""
).strip()


def _dumps(obj):
    return json.dumps(obj, ensure_ascii=False, default=str)


def _guard(request) -> web.Response | None:
    if not _TOKEN:
        return web.json_response(
            {"ok": False, "message": "node sync token not configured"}, status=503,
            dumps=_dumps,
        )
    auth = request.headers.get("Authorization", "")
    supplied = ""
    if auth.startswith("Bearer "):
        supplied = auth[len("Bearer "):].strip()
    elif auth.startswith("Basic "):
        import base64
        try:
            decoded = base64.b64decode(auth[6:]).decode("utf-8", "replace")
            supplied = decoded.split(":", 1)[1] if ":" in decoded else ""
        except Exception:
            supplied = ""
    else:
        supplied = request.headers.get("X-Node-Sync-Token", "").strip()
    if hmac.compare_digest(supplied, _TOKEN):
        return None
    return web.json_response(
        {"ok": False, "message": "unauthorized"}, status=401,
        headers={"WWW-Authenticate": 'Bearer realm="fuguoai-node-sync"'},
        dumps=_dumps,
    )


def _run_sync(fn, *args):
    loop = asyncio.get_running_loop()
    return loop.run_in_executor(None, fn, *args)


async def handle_status(request):
    denied = _guard(request)
    if denied:
        return denied
    try:
        data = await _run_sync(get_node_sync_store().status)
        return web.json_response({"ok": True, "data": data}, dumps=_dumps)
    except Exception as e:
        logger.exception(f"node-sync status 失败: {e}")
        return web.json_response(
            {"ok": False, "message": str(e)}, status=500, dumps=_dumps,
        )


async def handle_get_changes(request):
    denied = _guard(request)
    if denied:
        return denied
    try:
        query = request.rel_url.query
        since = int(query.get("since", 0) or 0)
        limit = int(query.get("limit", 1000) or 1000)
        exclude = (query.get("exclude_node") or "").strip() or None
        data = await _run_sync(
            get_node_sync_store().get_changes, since, limit, exclude
        )
        return web.json_response({"ok": True, "data": data}, dumps=_dumps)
    except Exception as e:
        logger.exception(f"node-sync get_changes 失败: {e}")
        return web.json_response(
            {"ok": False, "message": str(e)}, status=500, dumps=_dumps,
        )


async def handle_post_changes(request):
    denied = _guard(request)
    if denied:
        return denied
    try:
        body = await request.json()
        changes = body.get("changes") if isinstance(body, dict) else None
        if not isinstance(changes, list):
            return web.json_response(
                {"ok": False, "message": "changes must be a list"}, status=400,
                dumps=_dumps,
            )
        data = await _run_sync(get_node_sync_store().apply_changes, changes)
        return web.json_response({"ok": True, "data": data}, dumps=_dumps)
    except Exception as e:
        logger.exception(f"node-sync apply_changes 失败: {e}")
        return web.json_response(
            {"ok": False, "message": str(e)}, status=500, dumps=_dumps,
        )


async def handle_seed(request):
    denied = _guard(request)
    if denied:
        return denied
    try:
        data = await _run_sync(get_node_sync_store().seed_all)
        return web.json_response({"ok": True, "data": data}, dumps=_dumps)
    except Exception as e:
        logger.exception(f"node-sync seed 失败: {e}")
        return web.json_response(
            {"ok": False, "message": str(e)}, status=500, dumps=_dumps,
        )


async def handle_get_cursor(request):
    denied = _guard(request)
    if denied:
        return denied
    try:
        peer = (request.rel_url.query.get("peer_node") or "").strip()
        if not peer:
            return web.json_response(
                {"ok": False, "message": "peer_node required"}, status=400,
                dumps=_dumps,
            )
        cursor = await _run_sync(get_node_sync_store().get_cursor, peer)
        return web.json_response(
            {"ok": True, "data": {"peer_node": peer, "cursor": cursor}}, dumps=_dumps,
        )
    except Exception as e:
        logger.exception(f"node-sync get_cursor 失败: {e}")
        return web.json_response(
            {"ok": False, "message": str(e)}, status=500, dumps=_dumps,
        )


async def handle_post_cursor(request):
    denied = _guard(request)
    if denied:
        return denied
    try:
        body = await request.json()
        peer = str((body or {}).get("peer_node") or "").strip()
        cursor = int((body or {}).get("cursor") or 0)
        if not peer:
            return web.json_response(
                {"ok": False, "message": "peer_node required"}, status=400,
                dumps=_dumps,
            )
        saved = await _run_sync(get_node_sync_store().set_cursor, peer, cursor)
        return web.json_response(
            {"ok": True, "data": {"peer_node": peer, "cursor": saved}}, dumps=_dumps,
        )
    except Exception as e:
        logger.exception(f"node-sync set_cursor 失败: {e}")
        return web.json_response(
            {"ok": False, "message": str(e)}, status=500, dumps=_dumps,
        )


@register_routes
def register(app):
    app.add_routes(
        [
            web.get("/api/v1/node-sync/status", handle_status),
            web.get("/api/v1/node-sync/changes", handle_get_changes),
            web.post("/api/v1/node-sync/changes", handle_post_changes),
            web.post("/api/v1/node-sync/seed", handle_seed),
            web.get("/api/v1/node-sync/cursor", handle_get_cursor),
            web.post("/api/v1/node-sync/cursor", handle_post_cursor),
        ]
    )
