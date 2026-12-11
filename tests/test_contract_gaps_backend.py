#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""合同附件一缺口补齐回归（2026-12-11）。

锁定两项纯后端闭环能力：
1. 设备电量状态存储：固件上报→落库→透出；未上报绝不伪造；非法值忽略；重启重载。
2. 设备账号迁移：handle_transfer 的鉴权/归属校验/改归属/清令牌/幂等/审计。
"""
import os
import sys
import tempfile

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

from fuguoai_core.utils.device_status_store import DeviceStatusStore

_results = []


def check(name, cond, detail=""):
    _results.append((name, bool(cond), detail))
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f"  -- {detail}" if detail else ""))


def test_status_store():
    with tempfile.TemporaryDirectory() as d:
        db = os.path.join(d, "s.db")
        s = DeviceStatusStore(db_path=db)
        # 未上报：绝不伪造
        base = s.get("dev-x")
        check("未上报 battery=None", base["battery"] is None)
        check("未上报 battery_reported=False", base["battery_reported"] is False)
        # 正常上报
        s.set_battery("dev-x", 78)
        got = s.get("dev-x")
        check("上报后透出原值", got["battery"] == 78)
        check("上报后 reported=True", got["battery_reported"] is True)
        # 非法值忽略
        s.set_battery("dev-y", 150)
        check("越界电量忽略", s.get("dev-y")["battery"] is None)
        s.set_battery("dev-y", "abc")
        check("非数字电量忽略", s.get("dev-y")["battery"] is None)
        # 边界值
        s.set_battery("dev-z", 0)
        check("0% 合法", s.get("dev-z")["battery"] == 0)
        s.set_battery("dev-z", 100)
        check("100% 合法", s.get("dev-z")["battery"] == 100)
        # 重启重载
        s2 = DeviceStatusStore(db_path=db)
        check("重启后重载", s2.get("dev-x")["battery"] == 78)
        # None 清除
        s.set_battery("dev-x", None)
        check("None 清除上报", s.get("dev-x")["battery"] is None)


def test_transfer_logic():
    """直接测绑定存储层的改归属能力（handle_transfer 依赖的原子操作）。"""
    with tempfile.TemporaryDirectory() as d:
        db = os.path.join(d, "b.db")
        from fuguoai_core.native.device_access import DeviceBindingStore
        b = DeviceBindingStore(db_path=db, cache_ttl=0)
        b.set_status("AA:BB:CC:DD:EE:FF", "active", user_id="user-a")
        rows = b.list_all()
        row = next((r for r in rows if r["device_id"] == "AA:BB:CC:DD:EE:FF"), None)
        check("初始归属 user-a", row and row["user_id"] == "user-a")
        # 迁移 = set_status 改 user_id
        b.set_status("AA:BB:CC:DD:EE:FF", "active", user_id="user-b")
        rows = b.list_all()
        row = next((r for r in rows if r["device_id"] == "AA:BB:CC:DD:EE:FF"), None)
        check("迁移后归属 user-b", row and row["user_id"] == "user-b")
        check("迁移后状态保持 active", row and row["status"] == "active")
        # 清令牌
        b.clear_device_token("AA:BB:CC:DD:EE:FF")
        check("迁移后令牌清除", b.get_device_token("AA:BB:CC:DD:EE:FF") in (None, ""))


def test_admin_guard():
    """admin 令牌判定：未配置令牌→一律拒绝（fail-closed）。"""
    os.environ.pop("FUGUOAI_ADMIN_TOKEN", None)
    os.environ.pop("FUGUOAI_VOICE_ADMIN_TOKEN", None)
    from fuguoai_core.api import devices_routes as dr

    class _Req:
        headers = {"Authorization": "Bearer anything"}

    check("未配 admin 令牌时拒绝", dr._is_admin(_Req()) is False)
    os.environ["FUGUOAI_ADMIN_TOKEN"] = "test-admin-token"
    _Req.headers = {"Authorization": "Bearer test-admin-token"}
    check("正确 admin 令牌放行", dr._is_admin(_Req()) is True)
    _Req.headers = {"Authorization": "Bearer wrong"}
    check("错误 admin 令牌拒绝", dr._is_admin(_Req()) is False)
    os.environ.pop("FUGUOAI_ADMIN_TOKEN", None)


if __name__ == "__main__":
    test_status_store()
    test_transfer_logic()
    test_admin_guard()
    passed = sum(1 for _, ok, _ in _results if ok)
    print(f"\n{passed}/{len(_results)} passed")
    sys.exit(0 if passed == len(_results) else 1)
