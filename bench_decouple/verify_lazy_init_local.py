#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P0 懒初始化本地模拟连接验证（离线，不碰 canary/159）。

用真实 ConnectionHandler + mock 组件，直接驱动 _route_message 跑消息序列，
观测：
  1. 开关 true：hello 后组件仍未建（在线不说话零成本）
  2. listen 消息触发组件构建
  3. 二进制音频帧触发组件构建（若前面没触发）
  4. 开关 false：连接初始化即建组件（行为不变）

mock 掉 _initialize_tts/_initialize_asr/日志，避免真实 provider/网络。
"""
import asyncio
import json
import os
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mcp_stub  # noqa: F401

import types as _types

for _name, _attrs in (("markitdown", ("MarkItDown",)), ("cnlunar", ("Lunar",))):
    if _name not in sys.modules:
        _m = _types.ModuleType(_name)
        _m.__path__ = []
        for _a in _attrs:
            setattr(_m, _a, object)
        sys.modules[_name] = _m

from fuguoai_core.connection import ConnectionHandler

results = []


def check(name, cond, detail=""):
    results.append((name, cond))
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f"  -- {detail}" if detail else ""))


class MockTTS:
    def __init__(self):
        self.tts_text_queue = __import__("queue").Queue()
        self.tts_audio_queue = __import__("queue").Queue()
        self.voice = "default"

    async def open_audio_channels(self, conn):
        pass

    async def close(self):
        pass


class MockASR:
    interface_type = None

    def __init__(self):
        pass

    async def open_audio_channels(self, conn):
        pass

    async def close(self):
        pass


def make_handler(lazy):
    cfg = {
        "selected_module": {},
        "log": {},
        "exit_commands": ["退下"],
        "lazy_init": {"enabled": lazy},
        "prompt": None,
    }
    h = ConnectionHandler(cfg, None, None, None, None, None)
    h.device_id = "mock-device"
    h.loop = asyncio.get_running_loop()
    h.bind_completed_event.set()
    h.need_bind = False
    h.logger = _types.SimpleNamespace(bind=lambda **kw: _noop_logger())
    # mock 组件工厂
    h._initialize_tts = lambda: MockTTS()
    h._initialize_asr = lambda: MockASR()
    return h


def _noop_logger():
    class L:
        def debug(self, *a): pass
        def info(self, *a): pass
        def warning(self, *a): pass
        def error(self, *a): pass
    return L()


async def sim_lazy():
    h = make_handler(True)
    # 模拟 _background_initialize 的懒模式分支：跳过组件预建
    await h._initialize_private_config_async()
    assert h._components_init_future is None, "懒模式不应有构建future"

    # 1) hello 消息：不应触发组件构建。patch handleTextMessage 避免真实分派
    import fuguoai_core.connection as cm
    orig = cm.handleTextMessage

    async def fake_handle(conn, msg):
        pass

    cm.handleTextMessage = fake_handle
    try:
        await h._route_message(json.dumps({"type": "hello"}))
        check("lazy: hello后组件仍未建", h.tts is None and h.asr is None,
              f"tts={type(h.tts).__name__} asr={type(h.asr).__name__}")

        # 2) listen start 消息：触发组件构建
        await h._route_message(json.dumps({"type": "listen", "state": "start"}))
        check("lazy: listen触发组件构建", h.tts is not None and h.asr is not None,
              f"tts={type(h.tts).__name__} asr={type(h.asr).__name__}")
    finally:
        cm.handleTextMessage = orig


async def sim_lazy_audio_first():
    h = make_handler(True)
    await h._initialize_private_config_async()

    # 直接走二进制音频帧路径：mock _process_mqtt_audio_message 使其返回 False，
    # 后续音频处理依赖真实 vad/asr 的方法，无法离线跑完整链。
    # 这里只验证「音频帧到达前 _ensure_components_ready 被调用」这一触发点：
    triggered = []

    async def fake_ensure():
        triggered.append(1)
        h.tts = MockTTS()
        h.asr = MockASR()

    h._ensure_components_ready = fake_ensure

    # 构造最小二进制帧，让路由走到触发点后因缺 vad 而安全返回
    h.vad = None
    await h._route_message(b"\x00\x01\x02audio")
    # 注意 intercom 分支可能提前 return；本例 device 无 intercom session，继续
    check("lazy: 二进制音频帧触发ensure", len(triggered) == 1,
          f"triggered={len(triggered)}")


async def sim_nonlazy():
    h = make_handler(False)
    # 非懒模式：_background_initialize 会提交 _initialize_components
    await h._initialize_private_config_async()
    fut = h.executor.submit(h._initialize_components)
    fut.result(timeout=10)
    check("非lazy: 初始化即建组件", h.tts is not None and h.asr is not None,
          f"tts={type(h.tts).__name__} asr={type(h.asr).__name__}")


async def main():
    await sim_lazy()
    await sim_lazy_audio_first()
    await sim_nonlazy()


if __name__ == "__main__":
    asyncio.run(main())
    passed = sum(1 for _, ok in results if ok)
    total = len(results)
    print(f"\n{passed}/{total} passed")
    sys.exit(0 if passed == total else 1)
