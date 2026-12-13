# -*- coding: utf-8 -*-
"""服务商切换原地重建 TTS 实例回归（2026-12-13）。

背景：生产全局 router 模式，但设备 overlay 把 selected_module.TTS 降级为单厂商实例，
切 provider 因实例 class 不同无法只改属性。旧行为标记"需重连"却从不触发 → 用户切音色没反应；
中间方案"主动断连"是倒车。正解：原地重建实例（下一段生效、不掉线、不重连）。

覆盖：
1. 有 loop：provider 变更 → hot_reload=True / reconnect_required=False，WS 不关闭；
2. 重建 coroutine：initialize_tts 用新 config 造实例、open_audio_channels 挂载、self.tts 被替换；
3. self.config 更新为新配置（后续对话参数来源）；
4. 无 loop：降级 reconnect_required=True（配置已更新，重连后生效）；
5. 同 provider 换音色：仍走原地改属性，不重建实例。
"""
import asyncio
import copy
import sys
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, "/Users/xiongxiong/WorkBuddy/2026-09-14-17-40-10/fuguoai-server-v2")

import tests.test_config_hot_reload as base


class _FakeWS:
    def __init__(self):
        self.closed = False
        self.close_calls = 0

    async def close(self):
        self.close_calls += 1
        self.closed = True


class _FakeTTS:
    """模拟新造的 TTS 实例。"""
    def __init__(self, cls_name="TencentTTS"):
        self.cls_name = cls_name
        self.opened = 0
        self.voice = 0

    async def open_audio_channels(self, conn):
        self.opened += 1


class _Log:
    def bind(self, **kw):
        return self

    def info(self, *a):
        pass

    def warning(self, *a):
        pass


def _conn(loop=None, selected="AliyunTTS", voice="longanqin_v3"):
    conn = base.ConnectionHandler.__new__(base.ConnectionHandler)
    conn.device_id = "dev-hot-swap"
    b = {
        "selected_module": {"TTS": selected},
        "TTS": {selected: {"voice": voice, "speed": 1.0, "volume": 1.0}},
        "prompt": "base",
    }
    conn._base_config = copy.deepcopy(b)
    conn.config = copy.deepcopy(b)
    conn.logger = _Log()
    conn.loop = loop
    conn.websocket = _FakeWS()
    conn._server_close = False
    return conn


def test_provider_swap_hot_reload_no_disconnect():
    async def go():
        conn = _conn(loop=asyncio.get_running_loop(), selected="AliyunTTS")
        new_inst = _FakeTTS("TencentTTS")

        def fake_init(cfg):
            new_inst.voice = cfg["TTS"]["TencentTTS"]["voice"]
            return new_inst

        def overlay(cfg, did):
            cfg["selected_module"]["TTS"] = "TencentTTS"
            cfg["TTS"]["TencentTTS"] = {"voice": 402001, "speed": 1.0, "volume": 1.0}

        # patch 必须覆盖到 coroutine 真正执行完（request_config_reload 同步投递，
        # 重建 coroutine 在 loop 下一 tick 才跑），否则 patch 已撤销、走真的 initialize_tts。
        with patch("fuguoai_core.utils.agent_config_overlay.apply_device_overlay", overlay), \
             patch("fuguoai_core.utils.modules_initialize.initialize_tts", fake_init):
            r = conn.request_config_reload()
            assert r["applied"] is True
            assert r["hot_reload"] is True, r
            assert r["reconnect_required"] is False, r
            assert "下一段生效" in r["reason"], r["reason"]
            # config 更新为新 provider/音色
            assert conn.config["selected_module"]["TTS"] == "TencentTTS"
            assert conn.config["TTS"]["TencentTTS"]["voice"] == 402001
            # 等重建 coroutine 在 patch 仍生效时跑完
            await asyncio.sleep(0.05)
        assert conn.tts is new_inst, "self.tts 应被替换为新实例"
        assert new_inst.opened == 1, "新实例应 open_audio_channels 挂线程"
        assert new_inst.voice == 402001
        # WS 不该被关闭（不掉线）
        assert conn.websocket.close_calls == 0, "原地重建不应关闭 WS"

    asyncio.run(go())
    print("PASS provider_swap_hot_reload_no_disconnect")


def test_no_loop_degrades_to_reconnect():
    conn = _conn(loop=None, selected="AliyunTTS")
    def overlay(cfg, did):
        cfg["selected_module"]["TTS"] = "TencentTTS"
        cfg["TTS"]["TencentTTS"] = {"voice": 402001, "speed": 1.0, "volume": 1.0}
    with patch("fuguoai_core.utils.agent_config_overlay.apply_device_overlay", overlay):
        r = conn.request_config_reload()
    assert r["reconnect_required"] is True, r
    assert r["hot_reload"] is False, r
    # 即便降级，config 也已更新
    assert conn.config["selected_module"]["TTS"] == "TencentTTS"
    print("PASS no_loop_degrades_to_reconnect")


def test_same_provider_still_inplace_no_rebuild():
    async def go():
        conn = _conn(loop=asyncio.get_running_loop(), selected="TencentTTS", voice=402001)
        conn.tts = SimpleNamespace(voice=402001, speed=1.0, volume=1.0,
                                   _fallback_tts=SimpleNamespace(voice=9999),
                                   _prebuilt=("ws", "sid", 0, 9999999999))
        rebuild_called = []

        def overlay(cfg, did):
            cfg["TTS"]["TencentTTS"]["voice"] = 402000

        async def boom_open(conn):
            pass

        def fake_init(cfg):
            rebuild_called.append(1)
            return _FakeTTS("TencentTTS")

        with patch("fuguoai_core.utils.agent_config_overlay.apply_device_overlay", overlay), \
             patch("fuguoai_core.utils.modules_initialize.initialize_tts", fake_init):
            r = conn.request_config_reload()
            assert r["hot_reload"] is True
            assert r["reconnect_required"] is False
            await asyncio.sleep(0.05)
        assert not rebuild_called, "同 provider 换音色不应重建实例"
        assert conn.tts.voice == 402000, "应原地改属性"

    asyncio.run(go())
    print("PASS same_provider_still_inplace_no_rebuild")


if __name__ == "__main__":
    test_provider_swap_hot_reload_no_disconnect()
    test_no_loop_degrades_to_reconnect()
    test_same_provider_still_inplace_no_rebuild()
    print("ALL PROVIDER-HOT-SWAP TESTS PASSED")
