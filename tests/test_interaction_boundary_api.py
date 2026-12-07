"""交互退出/关系终止 API 接线 + 主动引擎闸门测试。"""
import asyncio
import os
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import fuguoai_core.api.proactive_routes as rmod


@pytest.fixture
def sandbox_boundary(monkeypatch):
    """交互边界状态写临时根，避免污染真实 data/。"""
    root = tempfile.mkdtemp(prefix="evo-boundary-api-") + os.sep
    from fuguoai_core.utils import interaction_boundary as ib
    monkeypatch.setattr(ib, "_get_project_dir", lambda: root)
    return root


@pytest.fixture
def build_app(monkeypatch):
    """每次调用新建 app：aiohttp Application 会绑 loop，跨 asyncio.run 复用会报错。"""
    monkeypatch.setattr(rmod, "api_guard", lambda req: {"user_id": "u1"})
    monkeypatch.setattr(rmod, "DeviceBindingStore", lambda: None)
    monkeypatch.setattr(rmod, "_get_owned_device", lambda b, uid, raw: {"device_id": "dev9"})

    async def _no_start(_app):
        return None

    monkeypatch.setattr(rmod, "_start_engine", _no_start)

    # terminate 端点会调 family_rag.suspend_all；测试中打桩避免拉起真实
    # embedding/config 链路（否则有未 await 的 load_config 协程警告）。
    import fuguoai_core.utils.family_rag as fr

    class _FakeFamilyRAG:
        def suspend_all(self, did, operator=""):
            return 2

        def restore_all(self, did, operator=""):
            return 2

    monkeypatch.setattr(fr, "get_family_rag", lambda: _FakeFamilyRAG())

    def _make():
        a = web.Application()
        rmod.register(a)
        return a

    return _make


async def _req(build_app, method, path, body=None):
    client = TestClient(TestServer(build_app()))
    await client.start_server()
    try:
        resp = await client.request(method, path, json=body)
        data = await resp.json()
        return resp.status, data
    finally:
        await client.close()


def test_pause_resume_status_roundtrip(build_app, sandbox_boundary):
    status, body = asyncio.run(_req(build_app, "POST", "/api/v1/devices/dev9/proactive/pause",
                                    {"duration_seconds": 60}))
    assert status == 200 and body["data"]["status"] == "paused"

    status, body = asyncio.run(_req(build_app, "GET", "/api/v1/devices/dev9/proactive/boundary"))
    assert status == 200 and body["data"]["quiet"] is True

    status, body = asyncio.run(_req(build_app, "POST", "/api/v1/devices/dev9/proactive/resume", {}))
    assert status == 200 and body["data"]["status"] == "active"

    status, body = asyncio.run(_req(build_app, "GET", "/api/v1/devices/dev9/proactive/boundary"))
    assert body["data"]["quiet"] is False


def test_pause_rejects_bad_duration(build_app, sandbox_boundary):
    status, body = asyncio.run(_req(build_app, "POST", "/api/v1/devices/dev9/proactive/pause",
                                    {"duration_seconds": 999999999}))
    assert status == 400 and body["error"] == "invalid_duration"


def test_terminate_requires_confirm(build_app, sandbox_boundary):
    status, body = asyncio.run(_req(build_app, "POST", "/api/v1/devices/dev9/proactive/terminate", {}))
    assert status == 400 and body["error"] == "confirm_required"


def test_terminate_restore_roundtrip(build_app, sandbox_boundary):
    status, body = asyncio.run(_req(build_app, "POST", "/api/v1/devices/dev9/proactive/terminate",
                                    {"confirm": "YES"}))
    assert status == 200
    assert body["data"]["status"] == "terminated"
    assert body["data"]["resume_requires_explicit"] is True

    status, body = asyncio.run(_req(build_app, "POST", "/api/v1/devices/dev9/proactive/restore",
                                    {"confirm": "YES"}))
    assert status == 200 and body["data"]["status"] == "active"


def test_manual_trigger_not_blocked_by_pause(build_app, sandbox_boundary, monkeypatch):
    """暂停停的是系统主动，不是用户开口：手动 trigger 仍可用。"""
    from fuguoai_core.utils import interaction_boundary as ib
    ib.pause("dev9", "u1", 0)

    fired = []

    class FakeEngine:
        def evaluate(self, device_id):
            return []

        def arbitrate(self, cands):
            return None

        async def fire(self, device_id, cand):
            fired.append((device_id, cand.text))
            return True

    monkeypatch.setattr(rmod, "get_proactive_engine", lambda: FakeEngine())
    status, body = asyncio.run(_req(build_app, "POST", "/api/v1/devices/dev9/proactive/trigger",
                                    {"text": "现在跟我聊"}))
    assert status == 200 and body["fired"] is True
    assert fired[0][1] == "现在跟我聊"


def test_engine_evaluate_respects_boundary(sandbox_boundary, monkeypatch):
    """暂停后 evaluate 不产生任何候选（系统主动被掐断）。"""
    import fuguoai_core.utils.proactive_engine as pe
    from fuguoai_core.utils import interaction_boundary as ib

    eng = pe.ProactiveEngine()
    eng._store.set_config("dev9", {
        "enabled": True,
        "triggers": {"time": False, "silence": True, "random": False, "family": False},
    })
    # 造一个“沉默回归”候选：直接塞 state 的 last_user_activity_ts
    eng._store._state["dev9"] = {
        "last_proactive_ts": 0,
        "last_user_activity_ts": int(__import__("time").time()) - 10 * 86400,
        "daily_count": {}, "said": [],
    }
    assert len(eng.evaluate("dev9")) >= 1  # 未暂停时有候选

    ib.pause("dev9", "u1", 0)
    assert eng.evaluate("dev9") == []  # 暂停后候选清零

    ib.resume("dev9", "u1")
    assert len(eng.evaluate("dev9")) >= 1  # 恢复后回来
