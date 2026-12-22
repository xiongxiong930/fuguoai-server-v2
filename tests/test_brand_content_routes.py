import asyncio
import json

from aiohttp import web

from fuguoai_core.api import brand_content_routes as routes
from fuguoai_core.utils.brand_content import build_items


DOCS = [
    {
        "id": "story-1",
        "title": "和平里这个名字的由来（公开资料，非甲方资料原文）",
        "text": "和平里因1952年亚太地区和平会议得名。辖区呈凸字形。",
        "category": "longtail",
        "tags": ["街道故事", "地名由来"],
        "tenant_id": "hepingli",
        "status": "published",
    },
    {
        "id": "internal-1",
        "title": "和小狸的回答边界",
        "text": "只说已确认资料里写明的事实。",
        "category": "core",
        "tags": ["话术规则"],
        "tenant_id": "hepingli",
        "status": "published",
    },
    {
        "id": "internal-2",
        "title": "资料口径差异提示（回答前先看）",
        "text": "两套资料口径不一致。",
        "category": "longtail",
        "tags": ["数据口径"],
        "tenant_id": "hepingli",
        "status": "published",
    },
]


class _Req:
    def __init__(self, query):
        self.query = query


class _FakeBKB:
    enabled = True

    def list_docs(self, status_filter=None, tenant_id=None):
        assert status_filter == "published"
        assert tenant_id == "hepingli"
        return DOCS


def test_route_registration():
    app = web.Application()
    routes.register_brand_content_routes(app)
    paths = {r.resource.canonical for r in app.router.routes()}
    assert "/api/v1/brand-content/items" in paths


def test_build_items_filters_internal_and_keeps_shape():
    items = build_items(DOCS)
    assert len(items) == 1
    item = items[0]
    assert item["id"] == "story-1"
    assert item["category"] == "story"
    assert item["title"] == "和平里这个名字的由来"
    assert item["summary"] == "和平里因1952年亚太地区和平会议得名。"
    assert item["paragraphs"]
    assert item["tags"] == ["街道故事", "地名由来"]


def test_route_returns_published_items_for_allowed_tenant(monkeypatch):
    monkeypatch.setattr(routes, "_allowed_tenants", lambda: {"hepingli"})
    monkeypatch.setattr(routes, "_bkb", lambda: _FakeBKB())

    resp = asyncio.run(routes._handle_items(_Req({"tenant_id": "hepingli"})))

    assert resp.status == 200
    assert resp.headers["Cache-Control"] == "public, max-age=300"
    body = json.loads(resp.text)
    assert body["code"] == 0
    assert body["data"]["total"] == 1
    assert body["data"]["items"][0]["id"] == "story-1"


def test_route_rejects_tenant_not_in_allowlist(monkeypatch):
    monkeypatch.setattr(routes, "_allowed_tenants", lambda: {"hepingli"})
    called = {"n": 0}

    def _boom():
        called["n"] += 1
        return _FakeBKB()

    monkeypatch.setattr(routes, "_bkb", _boom)

    resp = asyncio.run(routes._handle_items(_Req({"tenant_id": "other"})))

    assert resp.status == 403
    assert called["n"] == 0
