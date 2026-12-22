"""租户运行时配置：小程序通用壳按 AppID 拉品牌/文案/资源，不再写死在代码包。

- ``GET /api/v1/tenant/config?appid=wx...``
- ``GET /api/v1/tenant/logo?tenant_id=hepingli``
- 配置源：``TenantRuntime.appid_map`` + ``TenantRuntime.tenants``。
- 公开只读；租户不存在返回 404，小程序用本地兜底配置。
"""
import os
import re

from aiohttp import web

from fuguoai_config.config_loader import get_project_dir
from fuguoai_core.api.registry import register_routes
from fuguoai_core.utils.config_holder import get_config

_TENANT_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

_FIELDS = (
    "tenant_name", "brand_name", "role_name", "nav_title",
    "greeting", "intro", "default_device_name",
    "content_label", "content_title", "content_desc", "content_disclaimer",
    "logo_url", "feature_flags", "prompt",
)

# 街道切换页只需要摘要字段；public_enabled:false 可临时下架某街道。
_LIST_FIELDS = ("tenant_name", "brand_name", "nav_title", "logo_url")


def _runtime():
    cfg = get_config() or {}
    return cfg.get("TenantRuntime") or {}


def _tenants():
    rt = _runtime()
    tenants = rt.get("tenants") or {}
    return tenants if isinstance(tenants, dict) else {}


def _resolve_tenant(request: web.Request):
    appid = (request.query.get("appid") or "").strip()
    tenant_id = (request.query.get("tenant_id") or "").strip()

    if appid:
        mapping = _runtime().get("appid_map") or {}
        if isinstance(mapping, dict):
            tenant_id = str(mapping.get(appid) or tenant_id).strip()
    if not tenant_id or not _TENANT_RE.match(tenant_id):
        return None
    if tenant_id not in _tenants():
        return None
    return tenant_id


def _cors(resp: web.Response) -> web.Response:
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    resp.headers["Access-Control-Allow-Methods"] = "GET, OPTIONS"
    return resp


def _ok(data):
    resp = web.json_response({"code": 0, "message": "ok", "data": data})
    resp.headers["Cache-Control"] = "public, max-age=300"
    return _cors(resp)


def _err(code: int, message: str, http: int = 400):
    return _cors(web.json_response(
        {"code": code, "message": message, "data": None}, status=http))


def _config_payload(tenant_id: str, raw: dict) -> dict:
    out = {"tenant_id": tenant_id}
    for key in _FIELDS:
        if key in raw:
            out[key] = raw[key]
    out.setdefault("logo_url", f"/api/v1/tenant/logo?tenant_id={tenant_id}")
    out.setdefault("feature_flags", {})
    return out


@register_routes
def register_tenant_routes(app):
    app.router.add_get("/api/v1/tenant/config", _handle_config)
    app.router.add_get("/api/v1/tenant/logo", _handle_logo)
    app.router.add_get("/api/v1/tenant/list", _handle_list)
    app.router.add_options("/api/v1/tenant/config", _handle_options)
    app.router.add_options("/api/v1/tenant/logo", _handle_options)
    app.router.add_options("/api/v1/tenant/list", _handle_options)


async def _handle_options(request):
    return _cors(web.Response())


async def _handle_config(request: web.Request):
    tenant_id = _resolve_tenant(request)
    if not tenant_id:
        return _err(404, "tenant not found", 404)
    raw = _tenants().get(tenant_id) or {}
    return _ok(_config_payload(tenant_id, raw))


async def _handle_list(request: web.Request):
    """公开街道列表：供同一 AppID 的通用壳展示可切换街道。只读摘要。"""
    tenants = _tenants()
    items = []
    for tid, raw in tenants.items():
        if not isinstance(raw, dict):
            continue
        if raw.get("public_enabled") is False:
            continue
        tid = str(tid).strip()
        if not tid or not _TENANT_RE.match(tid):
            continue
        item = {"tenant_id": tid}
        for key in _LIST_FIELDS:
            if key in raw:
                item[key] = raw[key]
        item.setdefault("logo_url", f"/api/v1/tenant/logo?tenant_id={tid}")
        item.setdefault("brand_name", tid)
        items.append(item)
    return _ok({"items": items, "total": len(items)})


async def _handle_logo(request: web.Request):
    tenant_id = _resolve_tenant(request)
    if not tenant_id:
        return _err(404, "tenant not found", 404)

    root = os.path.realpath(os.path.join(get_project_dir(), "data", "tenant_assets"))
    path = os.path.realpath(os.path.join(root, tenant_id, "logo.png"))
    if not path.startswith(root + os.sep) or not os.path.isfile(path):
        return _err(404, "logo not found", 404)

    resp = web.FileResponse(path, headers={"Cache-Control": "public, max-age=86400"})
    resp.headers["Content-Type"] = "image/png"
    return _cors(resp)
