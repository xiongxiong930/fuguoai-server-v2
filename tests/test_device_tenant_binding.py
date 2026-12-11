#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""绑定链路自动租户映射回归测试（2026-12-11）。

锁定：小程序领 token 声明 tenant → 绑定写 device_tenant_map → 对话 resolve 命中。
核心契约：
  1. DeviceTenantStore 读写/持久化/未映射返回空
  2. bind_token issue(get) 往返 tenant_id
  3. resolve_tenant_id 动态映射优先于静态 yaml，未命中回退静态/default
  4. reset 后从库重载（重启场景）
"""
import os
import sys
import tempfile

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

from fuguoai_core.utils.device_tenant_store import DeviceTenantStore
from fuguoai_core.utils.bind_token_store import BindTokenStore
from fuguoai_core.utils import brand_kb
from fuguoai_core.utils import device_tenant_store

_results = []


def check(name, cond, detail=""):
    _results.append((name, cond, detail))
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f"  -- {detail}" if detail else ""))


def test_store_roundtrip():
    with tempfile.TemporaryDirectory() as d:
        db = os.path.join(d, "t.db")
        s = DeviceTenantStore(db_path=db)
        check("未映射返回空串", s.get("dev-x") == "")
        s.set("f85b1b50d960", "hepingli")
        check("写入后可读", s.get("f85b1b50d960") == "hepingli")
        s.set("dev-x", "default")
        check("可设置 default", s.get("dev-x") == "default")
        s.set("dev-x", "")
        check("空 tenant 删除映射", s.get("dev-x") == "")


def test_store_reload_after_restart():
    with tempfile.TemporaryDirectory() as d:
        db = os.path.join(d, "t.db")
        s1 = DeviceTenantStore(db_path=db)
        s1.set("dev-restart", "hepingli")
        s2 = DeviceTenantStore(db_path=db)
        check("重启后从库重载", s2.get("dev-restart") == "hepingli")


def test_token_tenant_roundtrip():
    with tempfile.TemporaryDirectory() as d:
        db = os.path.join(d, "t.db")
        s = BindTokenStore(db_path=db)
        r = s.issue("user-1", ttl=600, tenant_id="hepingli")
        rec = s.get(r["bind_token"])
        check("token 记录带 tenant", rec.get("tenant_id") == "hepingli", f"实际 {rec.get('tenant_id')}")
        r2 = s.issue("user-2", ttl=600)  # 主小程序不传
        rec2 = s.get(r2["bind_token"])
        check("不传 tenant 记录为空", not rec2.get("tenant_id"), f"实际 {rec2.get('tenant_id')!r}")


def test_resolve_priority():
    with tempfile.TemporaryDirectory() as d:
        db = os.path.join(d, "t.db")
        store = DeviceTenantStore(db_path=db)
        store.set("dev-dyn", "hepingli")
        cfg = {"BrandKB": {"device_tenant_map": {"dev-static": "static-tenant"}}}
        # 惰性 import 从 device_tenant_store 模块取函数，patch 该模块属性
        orig = device_tenant_store.get_device_tenant_store
        device_tenant_store.get_device_tenant_store = lambda: store
        try:
            check("动态映射优先", brand_kb.resolve_tenant_id(cfg, "dev-dyn") == "hepingli")
            check("静态映射回退", brand_kb.resolve_tenant_id(cfg, "dev-static") == "static-tenant")
            check("未命中走 default", brand_kb.resolve_tenant_id(cfg, "dev-none") == "default")
            store.set("dev-static", "hepingli")
            check("动态覆盖静态冲突", brand_kb.resolve_tenant_id(cfg, "dev-static") == "hepingli")
        finally:
            device_tenant_store.get_device_tenant_store = orig


def main():
    test_store_roundtrip()
    test_store_reload_after_restart()
    test_token_tenant_roundtrip()
    test_resolve_priority()
    failed = [r for r in _results if not r[1]]
    print()
    if failed:
        print(f"FAIL {len(failed)}/{len(_results)}:")
        for name, _, detail in failed:
            print(f"  - {name}  {detail}")
        sys.exit(1)
    print(f"OK all {len(_results)} passed")


if __name__ == "__main__":
    main()
