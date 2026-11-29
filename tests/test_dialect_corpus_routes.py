"""方言标本库 API：鉴权 fail-closed + 默认关写接口 503。"""
import asyncio

from aiohttp import test_utils, web

import fuguoai_core.api.dialect_corpus_routes as routes


def _app():
    app = web.Application()
    routes.register(app)
    return app


def test_spec_auth_fail_closed(monkeypatch):
    monkeypatch.setattr(routes, "api_guard", lambda req: web.Response(status=401))
    app = _app()

    async def _run():
        server = test_utils.TestServer(app)
        client = test_utils.TestClient(server)
        await server.start_server()
        try:
            return (await client.get("/api/v1/dialect-corpus/spec")).status
        finally:
            await client.close()
            await server.close()

    assert asyncio.run(_run()) == 401


def test_spec_ok_and_write_disabled(monkeypatch):
    monkeypatch.setattr(routes, "api_guard", lambda req: {"user_id": "u1"})
    monkeypatch.setattr(routes, "get_config", lambda: {"dialect_corpus": {"enabled": False}})
    app = _app()

    async def _run():
        server = test_utils.TestServer(app)
        client = test_utils.TestClient(server)
        await server.start_server()
        try:
            r1 = await client.get("/api/v1/dialect-corpus/spec")
            b1 = await r1.json()
            r2 = await client.post(
                "/api/v1/dialect-corpus/%E6%AD%A6%E6%B1%89/entries",
                json={"text": "吃了冇", "speaker_id": "s1"},
            )
            return r1.status, b1, r2.status
        finally:
            await client.close()
            await server.close()

    status, body, wstatus = asyncio.run(_run())
    assert status == 200 and body["ok"] is True
    assert body["data"]["collection_spec"]["sample_rate_hz"] == 16000
    assert body["data"]["enabled"] is False
    assert wstatus == 503


def test_offline_lexicon_endpoint_returns_phrases(monkeypatch):
    monkeypatch.setattr(routes, "api_guard", lambda req: {"user_id": "u1"})
    monkeypatch.setattr(routes, "get_config", lambda: {"dialect_corpus": {"enabled": True}})
    monkeypatch.setattr(routes.dc, "export_offline_lexicon",
                        lambda d: {"dialect": d, "phrases": ["吃了冇"], "count": 1})
    app = _app()

    async def _run():
        server = test_utils.TestServer(app)
        client = test_utils.TestClient(server)
        await server.start_server()
        try:
            r = await client.get("/api/v1/dialect-corpus/%E6%AD%A6%E6%B1%89/offline-lexicon")
            return r.status, await r.json()
        finally:
            await client.close()
            await server.close()

    status, body = asyncio.run(_run())
    assert status == 200 and body["data"]["phrases"] == ["吃了冇"]
