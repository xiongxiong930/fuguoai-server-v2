"""open_loops 端点接线测试：list/add/status/export/schema。

aiohttp Application 绑 loop，每次请求重建 app（避免跨 asyncio.run 复用）。
"""
import asyncio
import os
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import fuguoai_core.api.family_knowledge_routes as rmod
import fuguoai_core.utils.family_rag as fr


@pytest.fixture
def build_app(monkeypatch):
    """临时根的 FamilyRAG + 打桩鉴权/归属；每次新建 app。"""
    root = tempfile.mkdtemp(prefix="evo-openloops-api-")
    monkeypatch.setattr(fr, "get_project_dir", lambda: root)
    monkeypatch.setattr(rmod, "api_guard", lambda req: {"user_id": "u1"})
    monkeypatch.setattr(rmod, "DeviceBindingStore", lambda: _Bindings())
    store = fr.FamilyRAG({"FamilyRAG": {"enabled": True, "embedding": {"type": "local"}}})
    monkeypatch.setattr(rmod, "get_family_rag", lambda: store)

    class _Holder:
        pass

    def _make():
        a = web.Application()
        rmod.register(a)
        return a

    h = _Holder()
    h.make = _make
    h.store = store
    return h


class _Bindings:
    def list_all(self):
        return [{"device_id": "api_dev", "user_id": "u1"}]


async def _req(build_app, method, path, body=None):
    """返回 (status, json)，在 client 关闭前读完 body。"""
    client = TestClient(TestServer(build_app.make()))
    async with client:
        resp = await client.request(method, path, json=body) if body is not None \
            else await client.request(method, path)
        data = await resp.json()
        return resp.status, data


def test_add_list_status_export(build_app):
    """端到端：登记 → 列表 → 状态流转 → export 含 open_loops。"""
    h = build_app

    async def run():
        status, payload = await _req(h, "POST", "/api/v1/family-knowledge/api_dev/open-loops", {
            "content": "答应带女儿去动物园", "object": "女儿", "due_at": 1765000000,
        })
        assert status == 200
        fact = payload["data"]["fact"]
        assert fact["category"] == "commitment" and fact["active"] is False
        fid = fact["id"]

        status, payload = await _req(h, "GET", "/api/v1/family-knowledge/api_dev/open-loops")
        assert status == 200
        data = payload["data"]
        assert len(data["open_loops"]) == 1
        assert data["summary"]["open"] == 1

        status, payload = await _req(h, "GET", "/api/v1/family-knowledge/api_dev/open-loops?status=done")
        assert len(payload["data"]["open_loops"]) == 0

        status, payload = await _req(h, "POST", f"/api/v1/family-knowledge/api_dev/open-loops/{fid}/status", {
            "status": "done",
        })
        assert status == 200
        assert payload["data"]["fact"]["open_loop"]["status"] == "done"

        status, payload = await _req(h, "GET", "/api/v1/family-knowledge/api_dev/export")
        assert status == 200
        exported = payload["data"]
        assert len(exported["open_loops"]) == 1
        assert exported["open_loops"][0]["open_loop"]["status"] == "done"
        # 不进召回
        assert h.store.retrieve("api_dev", "动物园") == []

    asyncio.run(run())


def test_invalid_status_and_bad_body(build_app):
    """非法 status / 缺 content / 不存在的 fact_id 均正确拒绝。"""
    h = build_app

    async def run():
        status, payload = await _req(h, "POST", "/api/v1/family-knowledge/api_dev/open-loops", {
            "content": "答应还书",
        })
        fid = payload["data"]["fact"]["id"]

        status, payload = await _req(h, "POST", f"/api/v1/family-knowledge/api_dev/open-loops/{fid}/status", {
            "status": "garbage",
        })
        assert status == 400
        status, payload = await _req(h, "POST", f"/api/v1/family-knowledge/api_dev/open-loops/{fid}/status", {
            "status": "done",
        })
        assert status == 200
        status, payload = await _req(h, "POST", f"/api/v1/family-knowledge/api_dev/open-loops/{fid}/status", {
            "status": "done",
        })
        assert status == 200  # 幂等，仍命中

        status, payload = await _req(h, "POST", "/api/v1/family-knowledge/api_dev/open-loops", {"content": "x"})
        assert status == 400
        status, payload = await _req(h, "POST", "/api/v1/family-knowledge/api_dev/open-loops/not-exist/status", {
            "status": "done",
        })
        assert status == 404

    asyncio.run(run())


def test_schema_exposes_commitment(build_app):
    """schema 端点暴露 commitment 类别，供前端渲染待办录入表单。"""
    h = build_app

    async def run():
        status, payload = await _req(h, "GET", "/api/v1/family-knowledge/api_dev/schema")
        assert status == 200
        cats = payload["data"]["categories"]
        assert "commitment" in cats
        assert "待办" in cats["commitment"]["label"]

    asyncio.run(run())
