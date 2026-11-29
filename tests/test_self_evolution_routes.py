"""自进化体检 API 测试：只读、鉴权、状态判定。"""
import asyncio
import json
import os

from aiohttp import web, test_utils

import fuguoai_core.api.self_evolution_routes as routes


class _FakeStore:
    def list_facts(self, did):
        return [
            {"id": "a", "content": "A", "active": True, "conflict": True},
            {"id": "b", "content": "B", "active": False},
        ]

    def get_conflicts(self, did):
        return [{"pair": ["a", "b"], "facts": [{"content": "A"}, {"content": "B"}]}]

    def list_pending_corrections(self, did):
        return [{"id": "corr_1", "content": "C"}]


class _FakeBinding:
    def list_all(self):
        return [{"device_id": "probe:dev", "user_id": "u1"}]


def test_build_snapshot_counts_and_verdicts(monkeypatch, tmp_path):
    cfg = {
        "FamilyRAG": {"enabled": True, "min_score": 0.5, "intent_gate": True,
                      "extract": {"enabled": True}, "conflict_auto_resolve": "off"},
        "implicit_feedback": {"enabled": True},
        "ab_test": {"promotion": {"enabled": True}},
        "dialogue_eval": {"enabled": False},
        "global_experience": {"enabled": True},
        "correction_loop": {"enabled": True},
    }
    monkeypatch.setattr(routes, "get_config", lambda: cfg)
    monkeypatch.setattr(routes, "get_family_rag", lambda: _FakeStore())
    monkeypatch.setattr(routes, "get_project_dir", lambda: str(tmp_path))
    snap = routes.build_snapshot("probe:dev")
    d = snap["data"]
    assert d["facts"] == 2 and d["active_facts"] == 1
    assert d["conflict_groups"] == 1 and d["pending_corrections"] == 1
    by_name = {c["name"]: c for c in snap["capabilities"]}
    assert by_name["家庭 RAG"]["verdict"] == "ready"
    assert by_name["隐式反馈"]["verdict"] == "armed_empty"
    assert by_name["LLM 自评"]["verdict"] == "intentionally_off"
    assert snap["rag_config"]["min_score"] == 0.5


def test_build_snapshot_shows_l5_capabilities_and_counts(monkeypatch, tmp_path):
    """卡位A/B/C 在体检快照里可见：provenance 分布 + 沙盒提案 + 行动事件。"""
    cfg = {
        "FamilyRAG": {
            "enabled": True, "provenance": {"enabled": True, "inferred_confidence": 0.6},
        },
        "self_evolution_sandbox": {
            "enabled": True, "auto_apply": False,
            "boundaries": {"proactive": {"topic_demote_factor": {"min": 0, "max": 1}}},
        },
        "action_memory": {"enabled": True, "response_window_sec": 180},
    }
    monkeypatch.setattr(routes, "get_config", lambda: cfg)
    monkeypatch.setattr(routes, "get_family_rag", lambda: _FakeStore())
    monkeypatch.setattr(routes, "get_project_dir", lambda: str(tmp_path))

    # 造沙盒审计（1 proposed + 1 rollback）与行动事件（2 emitted + 1 responded）
    sb = os.path.join(str(tmp_path), "data", "self_evolution_sandbox")
    am = os.path.join(str(tmp_path), "data", "action_memory")
    os.makedirs(sb, exist_ok=True)
    os.makedirs(am, exist_ok=True)
    with open(os.path.join(sb, "audit.jsonl"), "w", encoding="utf-8") as f:
        f.write(json.dumps({"action": "proposed"}) + "\n")
        f.write(json.dumps({"action": "rollback"}) + "\n")
    with open(os.path.join(am, "events.jsonl"), "w", encoding="utf-8") as f:
        for ev in ("emitted", "emitted", "responded"):
            f.write(json.dumps({"device_id": "probe:dev", "event": ev}) + "\n")

    snap = routes.build_snapshot("probe:dev")
    d = snap["data"]
    assert d["sandbox_audit_rows"] == 2 and d["sandbox_proposals"] == 1
    assert d["action_events"] == 3 and d["action_emitted"] == 2 and d["action_responded"] == 1
    by_name = {c["name"]: c for c in snap["capabilities"]}
    assert by_name["记忆可信层"]["verdict"] == "ready"  # _FakeStore 有 2 条事实（默认 explicit）
    assert d["explicit_facts"] == 2 and d["inferred_facts"] == 0
    assert by_name["L5 自演化沙盒"]["verdict"] == "ready"
    assert by_name["行动→记忆回写"]["verdict"] == "ready"
    assert snap["rag_config"]["provenance"] is True
    assert snap["l5_config"]["sandbox_enabled"] is True
    assert snap["l5_config"]["boundaries_declared"] == 1


def test_health_endpoint_auth_fail_closed(monkeypatch):
    from aiohttp import web as aiohttp_web

    monkeypatch.setattr(routes, "api_guard", lambda req: aiohttp_web.Response(status=401))
    app = aiohttp_web.Application()
    routes.register(app)

    async def _run():
        server = test_utils.TestServer(app)
        client = test_utils.TestClient(server)
        await server.start_server()
        try:
            resp = await client.get("/api/v1/self-evolution/probe%3Adev/health")
            return resp.status
        finally:
            await client.close()
            await server.close()

    assert asyncio.run(_run()) == 401


def test_health_endpoint_ok(monkeypatch):
    monkeypatch.setattr(routes, "api_guard", lambda req: {"user_id": "u1"})
    monkeypatch.setattr(routes, "DeviceBindingStore", lambda: _FakeBinding())
    monkeypatch.setattr(routes, "build_snapshot", lambda did: {"device_id": did, "data": {"facts": 1}})
    app = web.Application()
    routes.register(app)

    async def _run():
        server = test_utils.TestServer(app)
        client = test_utils.TestClient(server)
        await server.start_server()
        try:
            resp = await client.get("/api/v1/self-evolution/probe%3Adev/health")
            body = await resp.json()
            return resp.status, body
        finally:
            await client.close()
            await server.close()

    status, body = asyncio.run(_run())
    assert status == 200
    assert body["ok"] is True and body["data"]["data"]["facts"] == 1
