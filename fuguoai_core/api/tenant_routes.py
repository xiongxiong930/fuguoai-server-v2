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


def _platforms():
    """平台层：TenantRuntime.platforms.<pid>（甄品汇等）。无配置返回空 dict。

    平台不是租户——它不承载设备/知识库/音色，只做客户分组 + 小程序外壳归属。
    兼容：老配置没有 platforms 段时返回 {}，所有解析走原逻辑。
    """
    rt = _runtime()
    platforms = rt.get("platforms") or {}
    return platforms if isinstance(platforms, dict) else {}


def _resolve_tenant(request: web.Request):
    """解析 tenant_id。appid 可映射到平台（如 zhenpinhui），此时用该平台的
    default_client 兜底到真实客户租户（如 hepingli），保证品牌配置仍取到客户。

    没有 platforms 配置 / appid 直接映射租户时，行为与旧版完全一致。
    """
    appid = (request.query.get("appid") or "").strip()
    tenant_id = (request.query.get("tenant_id") or "").strip()

    if appid:
        mapping = _runtime().get("appid_map") or {}
        if isinstance(mapping, dict):
            tenant_id = str(mapping.get(appid) or tenant_id).strip()
            # appid 映射到平台层（非租户）→ 用平台 default_client 兜底到客户租户
            if tenant_id and tenant_id not in _tenants() and tenant_id in _platforms():
                platform = _platforms().get(tenant_id) or {}
                if isinstance(platform, dict):
                    default_client = str(platform.get("default_client") or "").strip()
                    if default_client and default_client in _tenants():
                        tenant_id = default_client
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
    """公开街道列表：供同一 AppID 的通用壳展示可切换街道。只读摘要。

    ``?platform=zhenpinhui`` 只返回该平台名下的客户租户（两层关系：平台→客户）。
    不传 platform 时返回全部 public_enabled 租户——与旧版行为完全一致，老租户
    没有 platform 字段也能照常列出，向后兼容。
    """
    platform = (request.query.get("platform") or "").strip()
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
        # 平台归属过滤：只保留 platform 字段匹配的客户。老租户无该字段 → 不带
        # platform 参数时照常列出；带参数时不匹配（不会误混入别的平台）。
        tenant_platform = str(raw.get("platform") or "").strip()
        if platform and tenant_platform != platform:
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
