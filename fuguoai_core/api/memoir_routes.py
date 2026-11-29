"""回忆录产线 API（/api/v1/memoir）。用户态守卫 api_guard；默认关写接口 503。

- GET  /api/v1/memoir/{device_id}/chapters   时间轴章节
- GET  /api/v1/memoir/{device_id}/fragments  全部口述片段
- POST /api/v1/memoir/{device_id}/fragments  录入口述（text, stage?, era?, speaker?）
- GET  /api/v1/memoir/{device_id}/export     导出书稿（?format=markdown|json）
- GET  /api/v1/memoir/{device_id}/snapshot   体检快照
"""
import json
import logging

from aiohttp import web

from fuguoai_core.api.registry import register_routes
from fuguoai_core.guards import api_guard
from fuguoai_core.utils import memoir
from fuguoai_core.utils.config_holder import get_config

TAG = "memoir_routes"
logger = logging.getLogger(TAG)


def _dumps(o):
    return json.dumps(o, ensure_ascii=False)


def _cors(resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "content-type, authorization"
    return resp


def _ok(data):
    return _cors(web.json_response({"ok": True, "data": data}, dumps=_dumps))


def _err(status, message):
    return _cors(web.json_response({"code": status, "message": message}, status=status, dumps=_dumps))


def _guard(request):
    u = api_guard(request)
    return None if not isinstance(u, web.Response) else _cors(u)


async def _body(request):
    try:
        return await request.json()
    except Exception:
        return {}


async def handle_chapters(request):
    if e := _guard(request):
        return e
    return _ok({"chapters": memoir.build_chapters(request.match_info["device_id"])})


async def handle_fragments_get(request):
    if e := _guard(request):
        return e
    return _ok({"fragments": memoir.list_fragments(request.match_info["device_id"])})


async def handle_fragments_post(request):
    if e := _guard(request):
        return e
    cfg = get_config() or {}
    if not memoir.enabled(cfg):
        return _err(503, "回忆录产线未启用")
    b = await _body(request)
    frag = memoir.add_fragment(cfg, request.match_info["device_id"], b.get("text", ""),
                               b.get("stage", ""), b.get("era", ""), b.get("speaker", ""))
    if frag is None:
        return _err(400, "录入失败：text 至少 2 字")
    return _ok({"fragment": frag})


async def handle_export(request):
    if e := _guard(request):
        return e
    fmt = request.query.get("format", "markdown")
    if fmt not in ("markdown", "json"):
        fmt = "markdown"
    return _ok(memoir.export_manuscript(request.match_info["device_id"], fmt))


async def handle_snapshot(request):
    if e := _guard(request):
        return e
    return _ok(memoir.snapshot(get_config() or {}, request.match_info["device_id"]))


async def handle_options(request):
    return _cors(web.Response(status=204))


@register_routes
def register(app):
    routes = [
        ("GET", "/api/v1/memoir/{device_id}/chapters", handle_chapters),
        ("GET", "/api/v1/memoir/{device_id}/fragments", handle_fragments_get),
        ("POST", "/api/v1/memoir/{device_id}/fragments", handle_fragments_post),
        ("GET", "/api/v1/memoir/{device_id}/export", handle_export),
        ("GET", "/api/v1/memoir/{device_id}/snapshot", handle_snapshot),
    ]
    done = set()
    for method, path, handler in routes:
        app.router.add_route(method, path, handler)
        if path not in done:
            app.router.add_options(path, handle_options)
            done.add(path)
