"""小程序内容页公开接口：读取 BrandKB 已发布文档。

- ``GET /api/v1/brand-content/items?tenant_id=hepingli``
- 仅返回 ``BrandKB.public_content_tenants`` 明确放行的租户，跨租户不可见。
- 客户端失败时回退本地 data/content.js，所以本接口无登录要求。
"""
import re

from aiohttp import web

from fuguoai_core.api.registry import register_routes
from fuguoai_core.utils.brand_content import build_items
from fuguoai_core.utils.brand_kb import get_brand_kb, _DEFAULT_TENANT
from fuguoai_core.utils.config_holder import get_config

_TENANT_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _bkb():
    return get_brand_kb()


def _allowed_tenants():
    cfg = get_config() or {}
    bcfg = cfg.get("BrandKB") or {}
    raw = bcfg.get("public_content_tenants") or []
    if isinstance(raw, str):
        raw = [x.strip() for x in raw.split(",")]
    allowed = {str(x).strip() for x in raw if str(x).strip()}
    rt = cfg.get("TenantRuntime") or {}
    tenant_map = rt.get("tenants") or {}
    if isinstance(tenant_map, dict):
        allowed |= {str(k).strip() for k in tenant_map if str(k).strip()}
    tid = str(bcfg.get("tenant_id") or "").strip()
    if tid and tid != _DEFAULT_TENANT:
        allowed.add(tid)
    return allowed


def _cors(resp: web.Response) -> web.Response:
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    resp.headers["Access-Control-Allow-Methods"] = "GET, OPTIONS"
    return resp


def _ok(data):
    return _cors(web.json_response({"code": 0, "message": "ok", "data": data}))


def _err(code: int, message: str, http: int = 400):
    return _cors(web.json_response(
        {"code": code, "message": message, "data": None}, status=http))


@register_routes
def register_brand_content_routes(app):
    app.router.add_get("/api/v1/brand-content/items", _handle_items)
    app.router.add_options("/api/v1/brand-content/items", _handle_options)


async def _handle_options(request):
    return _cors(web.Response())


async def _handle_items(request: web.Request):
    tenant = (request.query.get("tenant_id") or "").strip()
    if not tenant or not _TENANT_RE.match(tenant):
        return _err(400, "invalid tenant_id")
    if tenant not in _allowed_tenants():
        return _err(403, "tenant not allowed", 403)

    bkb = _bkb()
    if not getattr(bkb, "enabled", False):
        return _err(503, "brand kb disabled", 503)

    try:
        docs = bkb.list_docs(status_filter="published", tenant_id=tenant)
    except Exception as e:
        return _err(500, f"list content failed: {e}", 500)

    items = build_items(docs)
    resp = _ok({"items": items, "total": len(items), "tenant_id": tenant})
    resp.headers["Cache-Control"] = "public, max-age=300"
    return resp
