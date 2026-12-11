#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""家庭授权 v1 回归：owner/member/viewer 权限边界与设备授权清理。"""
import os
import sys
import tempfile

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

from fuguoai_core.native.device_access import DeviceBindingStore
from fuguoai_core.utils.family_access_store import FamilyAccessStore

_results = []


def check(name, cond, detail=""):
    _results.append((name, bool(cond), detail))
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f"  -- {detail}" if detail else ""))


def main():
    with tempfile.TemporaryDirectory() as d:
        db = os.path.join(d, "family.db")
        store = FamilyAccessStore(db_path=db)
        binding = DeviceBindingStore(db_path=db, cache_ttl=0)
        did = "AA:BB:CC:DD:EE:FF"
        binding.set_status(did, "active", user_id="owner-1")

        fam = store.create_family("owner-1", "测试家庭")
        fid = fam["family_id"]
        store.add_member(fid, "member-1", "member", "owner-1")
        store.add_member(fid, "viewer-1", "viewer", "owner-1")
        store.grant_device(did, fid, "owner-1")

        check("owner 可见家庭", any(f["family_id"] == fid for f in store.list_families_for_user("owner-1")))
        check("member 可见家庭", any(f["family_id"] == fid for f in store.list_families_for_user("member-1")))
        check("viewer 可见家庭", any(f["family_id"] == fid for f in store.list_families_for_user("viewer-1")))

        check("owner admin 放行", store.can_access(binding, "owner-1", did, "admin"))
        check("member 写权限放行", store.can_access(binding, "member-1", did, "write"))
        check("member 管理权限拒绝", not store.can_access(binding, "member-1", did, "admin"))
        check("viewer 读权限放行", store.can_access(binding, "viewer-1", did, "read"))
        check("viewer 使用权限拒绝", not store.can_access(binding, "viewer-1", did, "use"))
        check("viewer 写权限拒绝", not store.can_access(binding, "viewer-1", did, "write"))
        check("外部用户拒绝", not store.can_access(binding, "outsider", did, "read"))

        roles = {
            "owner": store.role_for_device_owner("owner-1", did, "owner-1"),
            "member": store.role_for_device_owner("owner-1", did, "member-1"),
            "viewer": store.role_for_device_owner("owner-1", did, "viewer-1"),
        }
        check("角色解析正确", roles == {"owner": "owner", "member": "member", "viewer": "viewer"}, str(roles))

        accessible = store.accessible_device_ids(binding, "member-1", "read")
        check("成员设备列表包含授权设备", any(d.get("device_id") == did for d in binding.list_all() if d["device_id"] in accessible))

        store.revoke_device(did, fid, "owner-1")
        check("取消授权后 member 拒绝", not store.can_access(binding, "member-1", did, "read"))
        check("取消授权后 owner 仍可访问", store.can_access(binding, "owner-1", did, "admin"))

    passed = sum(1 for _, ok, _ in _results if ok)
    print(f"\n{passed}/{len(_results)} passed")
    sys.exit(0 if passed == len(_results) else 1)


if __name__ == "__main__":
    main()
