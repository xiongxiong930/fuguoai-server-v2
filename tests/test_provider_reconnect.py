# -*- coding: utf-8 -*-
"""服务商切换主动断连重连回归（2026-12-13）。

背景：切语音服务商（阿里→腾讯）时，旧行为只标记"需重连"却从不触发，
设备在线一直用旧引擎 → 用户感觉"声音切换没反应"。修复：provider 变更时
主动断连本连接，设备自动重连，握手时 apply_device_overlay 读新 provider 生效。

覆盖：
1. _schedule_provider_reconnect 在 loop 上真实调用 ws.close() 并置 _server_close；
2. ws 已关闭 / 无 ws 时不报错；
3. 无 loop 时安全跳过（配置已保存）；
4. request_config_reload provider 变更分支确实调度了断连；
5. 同 provider 换音色不触发断连。
"""
import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, "/Users/xiongxiong/WorkBuddy/2026-09-14-17-40-10/fuguoai-server-v2")

# 复用 test_config_hot_reload 的 mcp stub + 最小 conn 构造
import tests.test_config_hot_reload as base


class _FakeWS:
    def __init__(self, closed=False):
        self.closed = closed
        self.close_calls = 0

    async def close(self):
        self.close_calls += 1
        self.closed = True


class _Log:
    def bind(self, **kw):
        return self

    def info(self, *a):
        pass

    def warning(self, *a):
        pass


def _conn_with_loop(ws, with_loop=True):
    conn = base.ConnectionHandler.__new__(base.ConnectionHandler)
    conn.device_id = "dev-provider-reconnect"
    conn.logger = _Log()
    conn.websocket = ws
    conn._server_close = False
    if with_loop:
        conn.loop = asyncio.get_running_loop()
    else:
        conn.loop = None
    return conn


def test_schedule_close_calls_ws_close():
    async def go():
        ws = _FakeWS()
        conn = _conn_with_loop(ws)
        conn._schedule_provider_reconnect("TencentTTS")
        await asyncio.sleep(0.05)  # 让 run_coroutine_threadsafe 投递的任务跑完
        assert ws.close_calls == 1, f"ws.close 应被调用1次, got {ws.close_calls}"
        assert ws.closed is True
        assert conn._server_close is True, "应标记 server_initiated"

    asyncio.run(go())
    print("PASS schedule_close_calls_ws_close")


def test_schedule_close_ws_already_closed():
    async def go():
        ws = _FakeWS(closed=True)
        conn = _conn_with_loop(ws)
        conn._schedule_provider_reconnect("TencentTTS")
        await asyncio.sleep(0.05)
        assert ws.close_calls == 0, "已关闭的 ws 不应再 close"
    asyncio.run(go())
    print("PASS schedule_close_ws_already_closed")


def test_schedule_close_no_loop_safe():
    async def go():
        ws = _FakeWS()
        conn = _conn_with_loop(ws, with_loop=False)
        conn._schedule_provider_reconnect("TencentTTS")  # 不应抛异常
        await asyncio.sleep(0.02)
        assert ws.close_calls == 0
    asyncio.run(go())
    print("PASS schedule_close_no_loop_safe")


def test_provider_switch_schedules_disconnect():
    """provider 变更分支必须调用 _schedule_provider_reconnect。"""
    async def go():
        conn = base._make_conn(voice=1001, selected="EdgeTTS")
        conn._base_config["selected_module"]["TTS"] = "EdgeTTS"
        conn._base_config["TTS"]["EdgeTTS"] = {
            "voice": "zh-CN-XiaoxiaoNeural", "speed": 0, "volume": 0}
        conn.config = __import__("copy").deepcopy(conn._base_config)
        ws = _FakeWS()
        conn.websocket = ws
        conn.loop = asyncio.get_running_loop()
        conn._server_close = False
        with patch("fuguoai_core.utils.agent_config_overlay.apply_device_overlay",
                   base._overlay_voice(1005, provider="TencentTTS")):
            r = conn.request_config_reload()
        assert r["reconnect_required"] is True
        assert "主动断连" in r["reason"], r["reason"]
        await asyncio.sleep(0.05)
        assert ws.close_calls == 1, "provider 变更应触发断连"
    asyncio.run(go())
    print("PASS provider_switch_schedules_disconnect")


def test_same_provider_no_disconnect():
    """同 provider 换音色：原地热切，不应断连。"""
    async def go():
        conn = base._make_conn(voice=1001, selected="TencentTTS")
        ws = _FakeWS()
        conn.websocket = ws
        conn.loop = asyncio.get_running_loop()
        conn._server_close = False
        with patch("fuguoai_core.utils.agent_config_overlay.apply_device_overlay",
                   base._overlay_voice(1005)):
            r = conn.request_config_reload()
        assert r["hot_reload"] is True
        assert r["reconnect_required"] is False
        await asyncio.sleep(0.05)
        assert ws.close_calls == 0, "同 provider 换音色不应断连"
    asyncio.run(go())
    print("PASS same_provider_no_disconnect")


if __name__ == "__main__":
    test_schedule_close_calls_ws_close()
    test_schedule_close_ws_already_closed()
    test_schedule_close_no_loop_safe()
    test_provider_switch_schedules_disconnect()
    test_same_provider_no_disconnect()
    print("ALL PROVIDER-RECONNECT TESTS PASSED")
