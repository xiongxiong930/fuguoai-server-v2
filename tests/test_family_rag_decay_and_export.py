"""家庭记忆后端进化：零 token 时间衰减 + 可读导出。"""
import asyncio

import pytest
from aiohttp import test_utils, web

import fuguoai_core.api.family_knowledge_routes as routes
import fuguoai_core.utils.family_rag as fr


def test_decay_reorders_old_and_new_facts_without_mutation():
    facts = [
        {"id": "old", "content": "old", "vec": [1.0, 0.0]},
        {"id": "new", "content": "new", "vec": [0.92, 0.39]},
    ]
    q = [1.0, 0.0]
    plain = fr.FamilyRAG._cosine_topk(q, facts, 2, 0.0, 0.0)
    assert plain[0]["id"] == "old"

    decayed = fr.FamilyRAG._cosine_topk(
        q, facts, 2, 0.0, 0.0,
        decay=lambda f: 0.25 if f["id"] == "old" else 1.0,
    )
    assert decayed[0]["id"] == "new"
    assert facts[0]["id"] == "old" and "decay" not in facts[0]


def test_decay_config_defaults_off(tmp_path, monkeypatch):
    monkeypatch.setattr(fr, "get_project_dir", lambda: str(tmp_path))
    store = fr.FamilyRAG({"FamilyRAG": {"enabled": True, "embedding": {"type": "local"}}})
    assert store.decay_enabled is False
    store2 = fr.FamilyRAG({
        "FamilyRAG": {
            "enabled": True,
            "embedding": {"type": "local"},
            "decay": {"enabled": True, "half_life_days": 30, "floor": 0.1},
        }
    })
    assert store2.decay_enabled is True
    assert store2.decay_half_life_days == 30.0
    assert store2.decay_floor == 0.1


class _FakeStore:
    @staticmethod
    def _clean_fact(f):
        return {k: v for k, v in f.items() if k != "vec"}

    def list_facts(self, did):
        return [{"id": "a", "content": "A", "vec": [1.0], "active": True}]

    def get_conflicts(self, did):
        return [{"pair": ["a", "b"], "facts": [{"content": "A"}, {"content": "B"}]}]

    def list_pending_corrections(self, did):
        return [{"id": "corr_1", "content": "C", "vec": [0.9]}]


class _FakeBinding:
    def list_all(self):
        return [{"device_id": "export_probe", "user_id": "u1"}]


def test_export_endpoint_ok(monkeypatch):
    monkeypatch.setattr(routes, "api_guard", lambda req: {"user_id": "u1"})
    monkeypatch.setattr(routes, "DeviceBindingStore", lambda: _FakeBinding())
    monkeypatch.setattr(routes, "get_family_rag", lambda: _FakeStore())
    app = web.Application()
    routes.register(app)

    async def _run():
        server = test_utils.TestServer(app)
        client = test_utils.TestClient(server)
        await server.start_server()
        try:
            resp = await client.get("/api/v1/family-knowledge/export_probe/export")
            body = await resp.json()
            return resp.status, body
        finally:
            await client.close()
            await server.close()

    status, body = asyncio.run(_run())
    assert status == 200
    data = body["data"]
    assert data["facts"][0]["content"] == "A" and "vec" not in data["facts"][0]
    assert len(data["conflicts"]) == 1
    assert data["corrections"][0]["id"] == "corr_1"


def test_export_endpoint_unauth_fails_closed(monkeypatch):
    monkeypatch.setattr(routes, "api_guard", lambda req: web.Response(status=401))
    app = web.Application()
    routes.register(app)

    async def _run():
        server = test_utils.TestServer(app)
        client = test_utils.TestClient(server)
        await server.start_server()
        try:
            resp = await client.get("/api/v1/family-knowledge/export_probe/export")
            return resp.status
        finally:
            await client.close()
            await server.close()

    assert asyncio.run(_run()) == 401
