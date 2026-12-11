#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多用户隔离 v1 回归：设备归属查询必须按 user_id + 归一化 device_id。"""
import asyncio
import os
import sys
import tempfile

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

from fuguoai_core.api import agent_config_routes as acr
from fuguoai_core.api import voice_routes as vr
from fuguoai_core.native.device_access import DeviceBindingStore

_results = []


def check(name, cond, detail=""):
    _results.append((name, bool(cond), detail))
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f"  -- {detail}" if detail else ""))


def _binding(db_path):
    b = DeviceBindingStore(db_path=db_path, cache_ttl=0)
    b.set_status("AA:BB:CC:DD:EE:FF", "active", user_id="user-a")
    b.set_status("11:22:33:44:55:66", "active", user_id="user-b")
    return b


def test_owned_device_id():
    with tempfile.TemporaryDirectory() as d:
        b = _binding(os.path.join(d, "b.db"))
        check(
            "本人可按归一化 ID 命中",
            acr._owned_device_id(b, "user-a", "aa-bb-cc-dd-ee-ff") == "AA:BB:CC:DD:EE:FF",
        )
        check("他人设备不可命中", acr._owned_device_id(b, "user-b", "AA:BB:CC:DD:EE:FF") is None)
        check("空用户不可命中", acr._owned_device_id(b, "", "AA:BB:CC:DD:EE:FF") is None)


def test_agent_config_get_isolation():
    with tempfile.TemporaryDirectory() as d:
        b = _binding(os.path.join(d, "b.db"))
        old_guard, old_store, old_effective = acr.api_guard, acr.DeviceBindingStore, acr._effective
        acr.DeviceBindingStore = lambda: b
        acr._effective = lambda did: {"device_id": did, "prompt": "SECRET"}
        try:
            class Req:
                def __init__(self, did):
                    self.match_info = {"device_id": did}

            acr.api_guard = lambda _r: {"user_id": "user-b"}
            resp = asyncio.run(acr.handle_get(Req("AA:BB:CC:DD:EE:FF")))
            check("跨用户读取配置被拒", resp.status == 404, f"status={resp.status}")

            acr.api_guard = lambda _r: {"user_id": "user-a"}
            resp = asyncio.run(acr.handle_get(Req("aa-bb-cc-dd-ee-ff")))
            check("本人读取配置放行", resp.status == 200, f"status={resp.status}")
        finally:
            acr.api_guard, acr.DeviceBindingStore, acr._effective = (
                old_guard, old_store, old_effective
            )


def test_voice_owned_normalized():
    with tempfile.TemporaryDirectory() as d:
        b = _binding(os.path.join(d, "b.db"))
        old_store = vr.DeviceBindingStore
        vr.DeviceBindingStore = lambda: b
        try:
            check(
                "音色接口本人归属归一化命中",
                vr._owned("aa-bb-cc-dd-ee-ff", {"user_id": "user-a"}) is True,
            )
            check(
                "音色接口他人设备不命中",
                vr._owned("AA:BB:CC:DD:EE:FF", {"user_id": "user-b"}) is False,
            )
        finally:
            vr.DeviceBindingStore = old_store


if __name__ == "__main__":
    test_owned_device_id()
    test_agent_config_get_isolation()
    test_voice_owned_normalized()
    passed = sum(1 for _, ok, _ in _results if ok)
    print(f"\n{passed}/{len(_results)} passed")
    sys.exit(0 if passed == len(_results) else 1)
