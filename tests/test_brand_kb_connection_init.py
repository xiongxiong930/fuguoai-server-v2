# -*- coding: utf-8 -*-
"""回归：BrandKB 必须在常规连接路径初始化，不能只挂在私有配置路径上。

12-21 生产事故：read_config_from_api=false 时 _initialize_private_config_async
直接 return，旧代码只在那里赋 self.brand_kb。chat() 用 getattr(..., None)
静默跳过，日志没有 [brand-inject]，表现为知识库自检命中但对话完全不用。
"""
import asyncio
import os
import sys
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import mcp_stub  # noqa: F401  连接模块 import 链依赖 mcp SDK

for _name, _attrs in (("markitdown", ("MarkItDown",)), ("cnlunar", ("Lunar",))):
    if _name not in sys.modules:
        _m = types.ModuleType(_name)
        _m.__path__ = []
        for _a in _attrs:
            setattr(_m, _a, object)
        sys.modules[_name] = _m

import fuguoai_core.connection as conn_mod
from fuguoai_config.logger import setup_logging
from fuguoai_core.connection import ConnectionHandler


class _FakeBKB:
    enabled = True
    _emb_type = "local-st"


class _FakeAudio:
    async def open_audio_channels(self, conn):
        return None


def _cfg():
    return {
        "selected_module": {},
        "log": {},
        "exit_commands": ["退下"],
        "BrandKB": {
            "enabled": True,
            "top_k": 3,
            "min_score": 0.5,
            "rel_gap": 0.15,
            "embedding": {"type": "local-st"},
        },
    }


def test_init_brand_kb_without_private_config(monkeypatch):
    """read_config_from_api=false 也能直接拿到 BrandKB。"""
    seen = {}

    def fake_get_brand_kb(config):
        seen["config"] = config
        return _FakeBKB()

    monkeypatch.setattr(
        "fuguoai_core.utils.brand_kb.get_brand_kb", fake_get_brand_kb
    )
    h = ConnectionHandler(_cfg(), None, None, None, None, None)
    h.device_id = "D-TEST"
    assert getattr(h, "brand_kb", None) is None

    bkb = h._init_brand_kb()
    assert bkb is h.brand_kb
    assert isinstance(bkb, _FakeBKB)
    assert seen["config"].get("BrandKB", {}).get("enabled") is True


def test_components_init_calls_brand_kb(monkeypatch):
    """组件初始化（含懒初始化路径）必须调用 BrandKB 初始化。"""
    h = ConnectionHandler(_cfg(), None, None, None, None, None)
    h.device_id = "D-TEST"
    h.need_bind = False
    h.tts = _FakeAudio()
    h.asr = _FakeAudio()
    h.vad = object()

    calls = []

    def fake_init_bkb():
        calls.append(1)
        h.brand_kb = _FakeBKB()
        return h.brand_kb

    h._init_brand_kb = fake_init_bkb
    h._initialize_voiceprint = lambda: None
    h._initialize_memory = lambda: None
    h._initialize_intent = lambda: None
    h._init_report_threads = lambda: None
    h._init_prompt_enhancement = lambda: None
    h._inject_tool_call_fewshot = lambda: None

    monkeypatch.setattr(
        conn_mod.asyncio,
        "run_coroutine_threadsafe",
        lambda coro, loop: coro.close(),
    )
    monkeypatch.setattr(
        conn_mod, "create_connection_logger", lambda name: setup_logging()
    )

    h._initialize_components()

    assert calls == [1]
    assert isinstance(h.brand_kb, _FakeBKB)


def test_nondefault_tenant_keeps_brand_tool():
    """甲方租户实例常驻下发 search_brand_kb，中文问句不再被门控裁掉。"""
    cfg = _cfg()
    cfg["BrandKB"]["tenant_id"] = "hepingli"
    h = ConnectionHandler(cfg, None, None, None, None, None)
    h.device_id = "D-TEST"
    h.dialogue.dialogue = []
    funcs = [{"function": {"name": "search_brand_kb"}}]

    out = h._filter_tools_by_context(funcs, "和平里街道有多少社区")

    assert out == funcs
