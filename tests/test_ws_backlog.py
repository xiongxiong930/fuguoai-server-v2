# -*- coding: utf-8 -*-
"""阶段1连接层极薄：WS accept backlog 解析与传参回归测试。

锁两点：
  1. resolve_ws_backlog 默认 2048 / 配置覆盖 / 非法值回退（纯函数，零依赖）。
  2. WebSocketServer.start() 确实把 backlog 传进 websockets.serve（mock 捕获 kwargs），
     且 reuse_port 逻辑不被破坏、线协议相关参数（process_request）不变。

本地 Python3.13 缺 mcp/markitdown/cnlunar，import websocket_server 会连带
connection 插件链，故用 bench_decouple/local_stub.py 注入桩（测试脚手架，不改生产代码）。
"""
import asyncio
import os
import sys
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "bench_decouple"))

import local_stub  # noqa: F401,E402  注入 mcp/markitdown/cnlunar 桩

import websockets  # noqa: E402
import fuguoai_core.websocket_server as wsmod  # noqa: E402


def test_resolve_backlog_default():
    assert wsmod.resolve_ws_backlog({}) == 2048
    assert wsmod.resolve_ws_backlog(None) == 2048


def test_resolve_backlog_config_override():
    assert wsmod.resolve_ws_backlog({"backlog": 4096}) == 4096
    assert wsmod.resolve_ws_backlog({"backlog": "8192"}) == 8192


def test_resolve_backlog_invalid_falls_back():
    for bad in (0, -1, "abc", None, 1.5):
        assert wsmod.resolve_ws_backlog({"backlog": bad}) == 2048


def test_start_passes_backlog_to_serve(monkeypatch):
    """start() 把解析出的 backlog 传进 websockets.serve，且保留协议参数。"""
    captured = {}

    @asynccontextmanager
    async def fake_serve(handler, host, port, **kwargs):
        captured["handler"] = handler
        captured["host"] = host
        captured["port"] = port
        captured["kwargs"] = kwargs
        yield object()

    monkeypatch.setattr(websockets, "serve", fake_serve)

    # 构造一个最小 WebSocketServer：绕过 __init__ 的模块装配/鉴权，直接塞 config/logger
    server = object.__new__(wsmod.WebSocketServer)
    server.config = {
        "server": {"ip": "127.0.0.1", "port": 19999, "backlog": 4096},
    }
    server.logger = SimpleNamespace(bind=lambda **kw: server.logger, error=lambda *a, **k: None)

    # start() 里有 init_schema + asyncio.to_thread，用同步 noop 屏蔽；
    # 之后进入 serve 的无限 await，我们用超时中断。
    monkeypatch.setattr(
        "fuguoai_core.native.device_store.init_schema", lambda: None, raising=False
    )

    async def _run():
        try:
            await asyncio.wait_for(server.start(), timeout=0.3)
        except asyncio.TimeoutError:
            pass  # 预期：serve 内 await asyncio.Future()

    asyncio.run(_run())

    assert captured["port"] == 19999
    assert captured["kwargs"].get("backlog") == 4096
    assert captured["kwargs"].get("process_request") == server._http_response
    # FUGUOAI_WORKER_ID 未设时不应传 reuse_port
    assert "reuse_port" not in captured["kwargs"]
    # 网关层可观测：accept backlog gauge 已 set 为实际值
    gauges = wsmod.METRICS.snapshot_gauges()
    assert gauges.get("fuguoai_ws_accept_backlog", {}).get(()) == 4096


def test_start_backlog_without_config_defaults_2048(monkeypatch):
    captured = {}

    @asynccontextmanager
    async def fake_serve(handler, host, port, **kwargs):
        captured["kwargs"] = kwargs
        yield object()

    monkeypatch.setattr(websockets, "serve", fake_serve)
    server = object.__new__(wsmod.WebSocketServer)
    server.config = {"server": {"ip": "127.0.0.1", "port": 19998}}
    server.logger = SimpleNamespace(bind=lambda **kw: server.logger, error=lambda *a, **k: None)

    monkeypatch.setattr(
        "fuguoai_core.native.device_store.init_schema", lambda: None, raising=False
    )

    async def _run():
        try:
            await asyncio.wait_for(server.start(), timeout=0.3)
        except asyncio.TimeoutError:
            pass

    asyncio.run(_run())
    assert captured["kwargs"].get("backlog") == 2048
