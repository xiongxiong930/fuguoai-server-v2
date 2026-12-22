import asyncio
import json

from aiohttp import web

from fuguoai_core.api import tenant_routes as routes


RUNTIME = {
    "appid_map": {"wx-test-hepingli": "hepingli"},
    "tenants": {
        "hepingli": {
            "tenant_name": "和平里街道",
            "brand_name": "和平里 · AI 玩偶",
            "role_name": "和小狸",
            "nav_title": "和平里 · AI 玩偶",
            "greeting": "你好，我是和小狸",
            "intro": "一台会讲和平里故事的小玩偶。",
            "default_device_name": "和小狸玩偶",
            "content_label": "和平里 · 内容库",
            "content_title": "听和小狸讲街道的故事",
            "content_desc": "故事、百科，共 {total} 条，点开可读。",
            "content_disclaimer": "内容仅供了解和平里街道。",
            "logo_url": "/api/v1/tenant/logo?tenant_id=hepingli",
        }
    },
}


class _Req:
    def __init__(self, query):
        self.query = query


def test_route_registration():
    app = web.Application()
    routes.register_tenant_routes(app)
    paths = {r.resource.canonical for r in app.router.routes()}
    assert "/api/v1/tenant/config" in paths
    assert "/api/v1/tenant/logo" in paths
    assert "/api/v1/tenant/list" in paths


def test_config_resolved_by_appid(monkeypatch):
    monkeypatch.setattr(routes, "_runtime", lambda: RUNTIME)

    resp = asyncio.run(routes._handle_config(_Req({"appid": "wx-test-hepingli"})))

    assert resp.status == 200
    body = json.loads(resp.text)
    assert body["code"] == 0
    assert body["data"]["tenant_id"] == "hepingli"
    assert body["data"]["brand_name"] == "和平里 · AI 玩偶"
    assert body["data"]["content_desc"] == "故事、百科，共 {total} 条，点开可读。"
    assert resp.headers["Cache-Control"] == "public, max-age=300"


def test_unknown_appid_returns_404(monkeypatch):
    monkeypatch.setattr(routes, "_runtime", lambda: RUNTIME)

    resp = asyncio.run(routes._handle_config(_Req({"appid": "wx-unknown"})))

    assert resp.status == 404


def test_list_returns_tenants_and_hides_disabled(monkeypatch):
    runtime = {
        "appid_map": {},
        "tenants": {
            "hepingli": {"tenant_name": "和平里街道", "brand_name": "和平里 · AI 玩偶"},
            "otherstreet": {"tenant_name": "其他街道", "brand_name": "其他 · AI 玩偶"},
            "hidden": {"tenant_name": "隐藏", "public_enabled": False},
            "bad id": {"tenant_name": "非法 id"},
        },
    }
    monkeypatch.setattr(routes, "_runtime", lambda: runtime)

    resp = asyncio.run(routes._handle_list(_Req({})))

    assert resp.status == 200
    body = json.loads(resp.text)
    ids = [x["tenant_id"] for x in body["data"]["items"]]
    assert ids == ["hepingli", "otherstreet"]
    assert body["data"]["total"] == 2
    assert body["data"]["items"][0]["logo_url"] == "/api/v1/tenant/logo?tenant_id=hepingli"


def test_logo_route(monkeypatch, tmp_path):
    monkeypatch.setattr(routes, "_runtime", lambda: RUNTIME)
    monkeypatch.setattr(routes, "get_project_dir", lambda: str(tmp_path))
    logo_dir = tmp_path / "data" / "tenant_assets" / "hepingli"
    logo_dir.mkdir(parents=True)
    (logo_dir / "logo.png").write_bytes(b"png-bytes")

    resp = asyncio.run(routes._handle_logo(_Req({"tenant_id": "hepingli"})))

    assert resp.status == 200
    assert resp.headers["Content-Type"] == "image/png"
