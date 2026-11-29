"""回忆录 + 文创 API 冒烟：鉴权 fail-closed + 路由挂载 + 默认关。"""
import asyncio

from aiohttp import test_utils, web

import fuguoai_core.api.craft_routes as craft
import fuguoai_core.api.memoir_routes as memoir


def _status(app, path):
    async def _run():
        server = test_utils.TestServer(app)
        client = test_utils.TestClient(server)
        await server.start_server()
        try:
            return (await client.get(path)).status
        finally:
            await client.close()
            await server.close()
    return asyncio.run(_run())


def test_memoir_auth_fail_closed(monkeypatch):
    monkeypatch.setattr(memoir, "api_guard", lambda req: web.Response(status=401))
    assert _status(_memoir_app(), "/api/v1/memoir/d1/chapters") == 401


def _memoir_app():
    app = web.Application()
    memoir.register(app)
    return app


def test_memoir_export_ok(monkeypatch):
    monkeypatch.setattr(memoir, "api_guard", lambda req: {"user_id": "u1"})
    monkeypatch.setattr(memoir.memoir, "export_manuscript",
                        lambda did, fmt: {"title": "T", "content": "body"})
    assert _status(_memoir_app(), "/api/v1/memoir/d1/export") == 200


def test_craft_auth_fail_closed(monkeypatch):
    monkeypatch.setattr(craft, "api_guard", lambda req: web.Response(status=401))
    app = web.Application()
    craft.register(app)
    assert _status(app, "/api/v1/craft/patterns") == 401


def test_craft_write_disabled(monkeypatch):
    monkeypatch.setattr(craft, "api_guard", lambda req: {"user_id": "u1"})
    monkeypatch.setattr(craft, "get_config", lambda: {})

    async def _run():
        app = web.Application()
        craft.register(app)
        server = test_utils.TestServer(app)
        client = test_utils.TestClient(server)
        await server.start_server()
        try:
            r = await client.post("/api/v1/craft/patterns/original",
                                  json={"content": "云纹", "inheritor": "李"})
            return r.status
        finally:
            await client.close()
            await server.close()

    assert asyncio.run(_run()) == 503


def test_all_routes_mount():
    for mod, prefix in ((memoir, "memoir"), (craft, "craft")):
        app = web.Application()
        mod.register(app)
        paths = {str(r.resource.canonical) for r in app.router.routes()}
        assert any(f"/api/v1/{prefix}/" in p for p in paths)
