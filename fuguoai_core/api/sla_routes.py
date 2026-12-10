"""SLA 举证管理端点（admin token）。

- GET /api/v1/admin/ops/sla?days=30  按窗口返回可用性证据与原始心跳样本（近 20 条）。
样本不足时 insufficient_data=true，不用短窗口冒充长期 SLA。
"""
import os

from aiohttp import web

from fuguoai_core.api.registry import register_routes
from fuguoai_core.utils.sla_evidence import compute_sla


def _is_admin(request) -> bool:
    token = (os.environ.get("FUGUOAI_ADMIN_TOKEN")
             or os.environ.get("FUGUOAI_VOICE_ADMIN_TOKEN") or "").strip()
    if not token:
        return False
    auth = request.headers.get("Authorization", "")
    return auth.startswith("Bearer ") and auth[len("Bearer "):].strip() == token


def _cors(resp: web.Response) -> web.Response:
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type"
    resp.headers["Access-Control-Allow-Methods"] = "GET, OPTIONS"
    return resp


def _ok(data):
    return _cors(web.json_response({"code": 0, "message": "ok", "data": data}))


def _err(code, message, http=400):
    return _cors(web.json_response({"code": code, "message": message, "data": None}, status=http))


@register_routes
def register(app):
    app.router.add_get("/api/v1/admin/ops/sla", _handle_sla)
    app.router.add_options("/api/v1/admin/ops/sla", _handle_options)


async def _handle_sla(request):
    if not _is_admin(request):
        return _err(403, "admin token required", 403)
    try:
        days = int(request.query.get("days") or 30)
    except Exception:
        return _err(400, "days must be an integer")
    return _ok(compute_sla(days))


async def _handle_options(request):
    return _cors(web.Response(status=204))
