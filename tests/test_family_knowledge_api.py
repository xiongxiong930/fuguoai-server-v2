"""家庭知识 HTTP 管理 API 测试（conflicts / resolve 端点）。

不依赖真实鉴权/存储：monkeypatch api_guard / DeviceBindingStore / get_family_rag，
用 aiohttp TestClient 验证路由注册、鉴权守卫、入参校验、存储调用与响应形态。
"""

import os
import sys
import asyncio

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import fuguoai_core.api.family_knowledge_routes as rmod


class FakeStore:
    def __init__(self):
        self.enabled = True
        self.calls = []

    def get_conflicts(self, did):
        self.calls.append(("get_conflicts", did))
        return [
            {"pair": ["a1", "b1"], "facts": [
                {"id": "a1", "content": "爸爸对花粉过敏", "conflict": True, "resolved": False},
                {"id": "b1", "content": "爸爸不对花粉过敏", "conflict": True, "resolved": False},
            ]}
        ]

    def resolve_conflict(self, did, fact_id, strategy, resolver):
        self.calls.append(("resolve_conflict", did, fact_id, strategy, resolver))
        return True


def build_app(store):
    # 旁路鉴权 + 归属校验 + 单例
    rmod.api_guard = lambda req: {"user_id": "u1", "openid": "o1"}
    rmod.DeviceBindingStore = lambda: None
    rmod._resolve = lambda req, did: (None, did)
    rmod.get_family_rag = lambda config=None: store
    app = web.Application()
    rmod.register(app)
    return app


async def run():
    store = FakeStore()
    app = build_app(store)
    client = TestClient(TestServer(app))
    await client.start_server()

    # 1) GET /conflicts 正常
    resp = await client.get("/api/v1/family-knowledge/dev9/conflicts")
    assert resp.status == 200, resp.status
    body = await resp.json()
    assert body["ok"] is True
    assert len(body["data"]["conflicts"]) == 1
    assert body["data"]["conflicts"][0]["pair"] == ["a1", "b1"]
    assert store.calls[-1][0] == "get_conflicts"
    print("PASS GET /conflicts")

    # 2) POST /resolve 正常（默认 strategy=keep_both）
    resp = await client.post(
        "/api/v1/family-knowledge/dev9/resolve",
        json={"fact_id": "a1"},
    )
    assert resp.status == 200, resp.status
    body = await resp.json()
    assert body["data"]["resolved"] is True
    c = store.calls[-1]
    assert c[0] == "resolve_conflict" and c[2] == "a1" and c[3] == "keep_both" and c[4] == "human"
    print("PASS POST /resolve default")

    # 3) POST /resolve 指定 strategy + resolver
    resp = await client.post(
        "/api/v1/family-knowledge/dev9/resolve",
        json={"fact_id": "b1", "strategy": "override", "resolver": "ops"},
    )
    assert resp.status == 200, resp.status
    c = store.calls[-1]
    assert c[3] == "override" and c[4] == "ops"
    print("PASS POST /resolve override")

    # 4) 入参校验：缺 fact_id -> 400
    resp = await client.post("/api/v1/family-knowledge/dev9/resolve", json={"strategy": "merge"})
    assert resp.status == 400, resp.status
    print("PASS POST /resolve missing fact_id -> 400")

    # 5) 入参校验：非法 strategy -> 400
    resp = await client.post(
        "/api/v1/family-knowledge/dev9/resolve",
        json={"fact_id": "a1", "strategy": "explode"},
    )
    assert resp.status == 400, resp.status
    print("PASS POST /resolve bad strategy -> 400")

    # 6) store 返回 False（不存在/无冲突）-> 404
    store.resolve_conflict = lambda *a, **k: False
    resp = await client.post("/api/v1/family-knowledge/dev9/resolve", json={"fact_id": "zzz"})
    assert resp.status == 404, resp.status
    print("PASS POST /resolve not-found -> 404")

    await client.close()
    print("\nALL_FAMILY_KNOWLEDGE_API_TESTS_PASS")


if __name__ == "__main__":
    asyncio.run(run())
