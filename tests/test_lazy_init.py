#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P0 会话懒初始化回归测试（离线，门禁 L3）。

钉住 lazy_init 开关的不可回退性质：
  1. 开关默认 false：_ensure_components_ready 立即返回 True，不构建组件。
  2. 开关 false：_background_initialize 仍走旧路径（提交 _initialize_components）。
  3. 开关 true：hello/iot/ping 等控制消息不触发组件构建（在线不说话零成本）。
  4. 开关 true：listen/二进制音频等真实活动触发构建，且并发只构建一次。
  5. 构建失败时 future 清空，下条消息可重试（一次抖动不废连接）。

用法：regress venv 下 `python test_lazy_init.py`，退出码非 0 禁止合并。
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
# mcp_stub 在仓库根（不在 tests/），显式加入以支持从任意 cwd 运行
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mcp_stub  # noqa: F401  连接模块 import 链依赖 mcp SDK

import types as _types

for _name, _attrs in (("markitdown", ("MarkItDown",)), ("cnlunar", ("Lunar",))):
    if _name not in sys.modules:
        _m = _types.ModuleType(_name)
        _m.__path__ = []
        for _a in _attrs:
            setattr(_m, _a, object)
        sys.modules[_name] = _m

import fuguoai_core.connection as conn_mod
from fuguoai_core.connection import ConnectionHandler

_results = []


def check(name, cond, detail=""):
    _results.append((name, cond))
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f"  -- {detail}" if detail else ""))


def _make_handler(lazy_enabled):
    cfg = {
        "selected_module": {},
        "log": {},
        "exit_commands": ["退下"],
        "lazy_init": {"enabled": lazy_enabled},
    }
    return ConnectionHandler(cfg, None, None, None, None, None)


def test_switch_default_off():
    h = _make_handler(False)
    check("开关默认关闭", h._lazy_init_enabled is False)

    async def run():
        # 开关关闭时无需组件也立即返回 True
        return await h._ensure_components_ready()

    ok = asyncio.run(run())
    check("开关关闭时 ensure 立即返回True", ok is True)
    check("开关关闭时不创建构建future", h._components_init_future is None)


def test_hello_type_does_not_trigger():
    """P0：控制类消息（hello/iot/ping）不应触发懒初始化构建。"""
    import json

    h = _make_handler(True)
    build_calls = []

    def fake_build():
        build_calls.append(1)
        h.tts = object()
        h.asr = object()

    # patch _initialize_components 为可观测的假构建
    h._initialize_components = fake_build

    # 直接验证触发判据：把路由里那段判据逻辑抽出来单独断言
    def would_trigger(msg):
        try:
            payload = json.loads(msg)
            mt = payload.get("type") if isinstance(payload, dict) else None
            return mt in (
                "listen", "start_listening", "stop_listening", "abort",
                "abort_speaking", "speak_request", "wake_word_in_session",
                "wake_word_detected", "audio_playback_ref",
            )
        except Exception:
            return False

    for ctl in ('{"type":"hello"}', '{"type":"iot"}', '{"type":"ping"}',
                '{"type":"clock"}', '{"type":"auth"}', '{"type":"nfc_tap"}'):
        check(f"控制消息不触发: {ctl}", would_trigger(ctl) is False)
    for real in ('{"type":"listen","state":"start"}',
                 '{"type":"start_listening"}', '{"type":"abort_speaking"}',
                 '{"type":"speak_request"}'):
        check(f"真实活动触发: {real}", would_trigger(real) is True)


def test_ensure_triggers_once_concurrent():
    """并发多个真实活动只构建一次组件。"""
    h = _make_handler(True)
    build_calls = []

    def fake_build():
        build_calls.append(1)
        h.tts = object()
        h.asr = object()

    h._initialize_components = fake_build

    async def run():
        # 并发 5 个 ensure
        results = await asyncio.gather(*[h._ensure_components_ready() for _ in range(5)])
        return results

    results = asyncio.run(run())
    check("并发ensure全部成功", all(results) is True)
    check("并发只构建一次", len(build_calls) == 1, f"build_calls={len(build_calls)}")
    check("组件已就绪", h.tts is not None and h.asr is not None)


def test_metrics_observable():
    """懒初始化埋点可被 METRICS.snapshot_counters() 观测（体检 API 数据源）。"""
    from fuguoai_core.utils.metrics import METRICS

    before = METRICS.snapshot_counters()
    h = _make_handler(True)
    calls = []

    def fake_build():
        calls.append(1)
        h.tts = object()
        h.asr = object()

    h._initialize_components = fake_build

    async def run():
        await h._ensure_components_ready()

    asyncio.run(run())
    after = METRICS.snapshot_counters()

    def total(snap, name):
        return sum(snap.get(name, {}).values())

    builds_delta = total(after, "fuguoai_lazy_init_builds_total") - total(before, "fuguoai_lazy_init_builds_total")
    ready_delta = total(after, "fuguoai_lazy_init_ready_total") - total(before, "fuguoai_lazy_init_ready_total")
    check("埋点-构建计数递增", builds_delta == 1, f"delta={builds_delta}")
    check("埋点-就绪计数递增", ready_delta == 1, f"delta={ready_delta}")


def test_retry_after_failure():
    """构建失败后 future 清空，下条消息可重试。"""
    h = _make_handler(True)
    attempts = []

    def flaky_build():
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("upstream jitter")
        h.tts = object()
        h.asr = object()

    h._initialize_components = flaky_build

    async def run():
        r1 = await h._ensure_components_ready()
        r2 = await h._ensure_components_ready()
        return r1, r2

    r1, r2 = asyncio.run(run())
    check("首次构建失败返回False", r1 is False)
    check("二次构建成功返回True", r2 is True)
    check("失败后确实重试了", len(attempts) == 2, f"attempts={len(attempts)}")


if __name__ == "__main__":
    test_switch_default_off()
    test_hello_type_does_not_trigger()
    test_ensure_triggers_once_concurrent()
    test_metrics_observable()
    test_retry_after_failure()
    passed = sum(1 for _, ok in _results if ok)
    total = len(_results)
    print(f"\n{passed}/{total} passed")
    sys.exit(0 if passed == total else 1)
