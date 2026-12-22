# -*- coding: utf-8 -*-
"""OTA handle_post/handle_get 的 CancelledError 打断回归（2026-12-23）。

病灶：try/except Exception 里才给 response 赋值，finally 无条件
`self._add_cors_headers(response); return response`。当 await 被
asyncio.CancelledError 打断（客户端断开 / 服务关停）时：
  1. CancelledError 属 BaseException，不被 `except Exception` 捕获 → response 从未赋值；
  2. finally 里访问 response → UnboundLocalError，掩盖真正的取消原因；
  3. finally 里的 `return response` 还会吞掉取消信号。

生产证据：12-22 17:32 前 159 日志 ota_handler.py:427 UnboundLocalError。

锁三件事：
① POST 被取消 → CancelledError 原样传播（不是 UnboundLocalError）
② GET 被取消 → 同上
③ 正常路径仍返回 200 + CORS 头（零行为变化）
"""
import asyncio

import pytest

from fuguoai_core.api.ota_handler import OTAHandler


def _handler():
    return OTAHandler({"server": {"auth": {}}, "ota": {}})


class _CancelledReq:
    """在 await request.text() 处抛 CancelledError，模拟连接中途被取消。"""
    headers = {"device-id": "dev1", "client-id": "cli1"}

    async def text(self):
        raise asyncio.CancelledError()


class _OkReq:
    headers = {"device-id": "dev1", "client-id": "cli1"}

    async def text(self):
        return "{}"


def test_post_cancelled_propagates():
    """POST 被取消时 CancelledError 必须原样传播，不得变成 UnboundLocalError。"""
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(_handler().handle_post(_CancelledReq()))


def test_get_cancelled_propagates(monkeypatch):
    """GET 无 await，用 get_local_ip 抛 CancelledError 模拟协程被取消。"""
    def _boom():
        raise asyncio.CancelledError()

    monkeypatch.setattr("fuguoai_core.api.ota_handler.get_local_ip", _boom)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(_handler().handle_get(None))


def test_post_normal_keeps_cors():
    """正常路径零行为变化：200 + CORS 三件套仍在。"""
    resp = asyncio.run(_handler().handle_post(_OkReq()))
    assert resp.status == 200
    assert resp.headers.get("Access-Control-Allow-Origin") == "*"
    assert "device-id" in resp.headers.get("Access-Control-Allow-Headers", "")
