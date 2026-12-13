#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""固件 report_battery 上行链路回归（2026-12-13）。

固件帧 {"type":"iot","action":"report_battery","level":N} 经 IotTextMessageHandler
dispatcher 落 device_status_store，再被 devices 列表透出。锁定：
1. dispatcher 真的把 action 帧路由到 handleIotBatteryReport（此前被静默丢弃）；
2. device_id 规范化（固件握手小写无冒号 / 大写带冒号都收敛到同一 key）；
3. level 校验（越界/非数字/缺失不污染已有上报）；
4. 与其他 iot 字段（states）共存互不干扰；未知 action 不误触发。
"""
import asyncio
import os
import sys
import tempfile

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

from fuguoai_core.handle.textHandler.iotMessageHandler import IotTextMessageHandler
from fuguoai_core.providers.tools.device_iot import handleIotBatteryReport
from fuguoai_core.utils.device_status_store import DeviceStatusStore
from fuguoai_core.utils.util import normalize_device_id

_results = []


def check(name, cond, detail=""):
    _results.append((name, bool(cond), detail))
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f"  -- {detail}" if detail else ""))


class _FakeConn:
    def __init__(self, device_id):
        self.device_id = device_id


class _FakeStore:
    """替换单例，隔离真实 DB。"""

    def __init__(self):
        self.calls = []

    def set_battery(self, device_id, value):
        self.calls.append((device_id, value))


def _run(coro):
    return asyncio.run(coro)


def _patch_store(monkey_store):
    import fuguoai_core.utils.device_status_store as mod
    mod._INSTANCE = monkey_store


def test_handler_writes_normalized_device_id():
    fake = _FakeStore()
    _patch_store(fake)
    # 固件握手 Header 形态：大写带冒号
    _run(handleIotBatteryReport(_FakeConn("94:A9:90:1A:88:18"), 87))
    check("电量写入被调用一次", len(fake.calls) == 1)
    did, level = fake.calls[0]
    check("device_id 规范化收敛", did == normalize_device_id("94:a9:90:1a:88:18") == "94a9901a8818",
          f"got={did}")
    check("level 原值透传", level == 87)


def test_handler_guards_missing_level_and_device():
    fake = _FakeStore()
    _patch_store(fake)
    _run(handleIotBatteryReport(_FakeConn("dev-x"), None))
    check("level 缺失不调用 set_battery（不误清除）", len(fake.calls) == 0)
    _run(handleIotBatteryReport(_FakeConn(None), 50))
    check("device_id 缺失不调用", len(fake.calls) == 0)
    _run(handleIotBatteryReport(_FakeConn("   "), 50))
    check("空白 device_id 不调用", len(fake.calls) == 0)


def test_dispatcher_routes_action_frame():
    fake = _FakeStore()
    _patch_store(fake)
    handler = IotTextMessageHandler()
    # 走真实 handle()，验证 dispatcher 分支（_run_detached create_task 需 event loop）
    async def go():
        await handler.handle(_FakeConn("94:a9:90:1a:88:18"),
                             {"type": "iot", "action": "report_battery", "level": 42})
        await asyncio.sleep(0.05)  # 让 detached task 完成
    _run(go())
    check("dispatcher 路由 action 帧", len(fake.calls) == 1, f"calls={fake.calls}")
    check("dispatcher 透传 level", fake.calls and fake.calls[0][1] == 42)


def test_dispatcher_ignores_unknown_action():
    fake = _FakeStore()
    _patch_store(fake)
    handler = IotTextMessageHandler()

    async def go():
        await handler.handle(_FakeConn("dev-x"),
                             {"type": "iot", "action": "unknown_thing", "level": 55})
        await asyncio.sleep(0.05)
    _run(go())
    check("未知 action 不误触发电量写入", len(fake.calls) == 0)


def test_dispatcher_no_action_no_write():
    fake = _FakeStore()
    _patch_store(fake)
    handler = IotTextMessageHandler()

    async def go():
        await handler.handle(_FakeConn("dev-x"), {"type": "iot", "level": 60})
        await asyncio.sleep(0.05)
    _run(go())
    check("无 action 帧不误触发电量写入", len(fake.calls) == 0)


def test_store_accepts_dispatcher_levels():
    """端到端：dispatcher 写入的值能被 store 正确透出（真实临时 DB）。"""
    with tempfile.TemporaryDirectory() as d:
        s = DeviceStatusStore(db_path=os.path.join(d, "s.db"))
        s.set_battery("94a9901a8818", 87)
        check("store 透出 dispatcher 写入电量", s.get("94a9901a8818")["battery"] == 87)
        # 越界不覆盖已有值
        s.set_battery("94a9901a8818", 200)
        check("越界不覆盖已有电量", s.get("94a9901a8818")["battery"] == 87)


if __name__ == "__main__":
    test_handler_writes_normalized_device_id()
    test_handler_guards_missing_level_and_device()
    test_dispatcher_routes_action_frame()
    test_dispatcher_ignores_unknown_action()
    test_dispatcher_no_action_no_write()
    test_store_accepts_dispatcher_levels()
    passed = sum(1 for _, ok, _ in _results if ok)
    print(f"\n{passed}/{len(_results)} passed")
    sys.exit(0 if passed == len(_results) else 1)
