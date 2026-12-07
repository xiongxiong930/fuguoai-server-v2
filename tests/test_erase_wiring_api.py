"""handle_clear 接线测试：清空家庭记忆时确实触发跨模块级联，且级联失败不阻断。"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import fuguoai_core.api.family_knowledge_routes as rmod


class FakeStore:
    enabled = True

    def __init__(self):
        self.cleared = []

    def _clean_fact(self, f):
        return f

    def list_facts(self, did):
        return [{"id": "f1", "content": "测试事实"}]

    def clear(self, did):
        self.cleared.append(did)
        return 1


def _build(store, cascade_fn):
    app = web.Application()
    rmod.register(app)
    return app


def _patch(monkeypatch, store, cascade_fn):
    """用 monkeypatch 注入，测试结束自动恢复，避免污染其它测试模块的 api_guard。"""
    monkeypatch.setattr(rmod, "api_guard", lambda req: {"user_id": "u1"})
    monkeypatch.setattr(rmod, "DeviceBindingStore", lambda: None)
    monkeypatch.setattr(rmod, "_resolve", lambda req, did: (None, did))
    monkeypatch.setattr(rmod, "get_family_rag", lambda config=None: store)
    monkeypatch.setattr(rmod, "erase_device_data", cascade_fn)
    monkeypatch.setattr(rmod, "record_erasure", lambda *a, **k: True)


def test_clear_triggers_cascade_and_returns_it(monkeypatch):
    calls = []
    store = FakeStore()
    result = {"device_id": "dev9", "results": {"global_experience_events": 2},
              "total": 2, "errors": []}

    def cascade(did, operator, action):
        calls.append((did, operator, action))
        return result

    _patch(monkeypatch, store, cascade)

    async def run():
        client = TestClient(TestServer(_build(store, cascade)))
        await client.start_server()
        try:
            resp = await client.delete(
                "/api/v1/family-knowledge/dev9/all", json={"confirm": "YES"}
            )
            assert resp.status == 200, resp.status
            body = await resp.json()
            assert body["data"]["removed"] == 1
            assert body["data"]["cascade"] == result
        finally:
            await client.close()

    asyncio.run(run())
    assert store.cleared == ["dev9"]
    assert calls == [("dev9", "u1", "clear")]


def test_clear_not_blocked_by_cascade_exception(monkeypatch):
    store = FakeStore()

    def boom(*a, **k):
        raise RuntimeError("sidecar 权限异常")

    _patch(monkeypatch, store, boom)

    async def run():
        client = TestClient(TestServer(_build(store, boom)))
        await client.start_server()
        try:
            resp = await client.delete(
                "/api/v1/family-knowledge/dev9/all", json={"confirm": "YES"}
            )
            body = await resp.json()
            return resp.status, body
        finally:
            await client.close()

    status, body = asyncio.run(run())
    # 双重 fail-soft：即使级联调用抛异常，主清空仍 200，且降级结果可核查
    assert status == 200
    assert body["data"]["removed"] == 1
    assert body["data"]["cascade"]["errors"] == ["cascade_unexpected"]
    assert store.cleared == ["dev9"]
