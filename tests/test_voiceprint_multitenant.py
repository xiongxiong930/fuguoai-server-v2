# -*- coding: utf-8 -*-
"""多用户/多家庭声纹隔离测试（本地 mock，零触网、零真实密钥）。

覆盖：
- derive_group_id 确定性/腾讯云合法字符/跨用户隔离；
- registry_path_for 默认组兼容存量、派生组独立文件；
- get_voiceprint_provider 多租户开关：开→每用户独立单例+独立 group；关→单 group；
- get_user_for_device 从 device_binding 查归属 + TTL 缓存。
"""
import os
import sys
import json
import sqlite3
import tempfile

_TMP = tempfile.mkdtemp(prefix="vp_mt_")
os.environ["FUGUOAI_DATA_DIR"] = _TMP

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import fuguoai_core.utils.voiceprint_provider as vp  # noqa: E402

PASS = 0


def ok(msg):
    global PASS
    PASS += 1
    print(f"  ✓ {msg}")


def test_derive_group_id():
    f = vp.derive_group_id
    assert f("fuguoai_family_02", "") == "fuguoai_family_02"
    a = f("fuguoai_family_02", "userA")
    b = f("fuguoai_family_02", "userB")
    assert a == f("fuguoai_family_02", "userA"), "确定性"
    assert a != b, "跨用户必须不同 group"
    assert a.startswith("fuguoai_family_02_u")
    import re
    assert re.fullmatch(r"[A-Za-z0-9_]+", a), "腾讯云 GroupId 仅字母数字/下划线"
    assert len(a) <= 128
    ok("derive_group_id：确定性/隔离/合法字符/长度")


def test_registry_path():
    rp = vp.registry_path_for
    assert rp("fuguoai_family_02", "fuguoai_family_02") == vp._REGISTRY_PATH
    derived = vp.derive_group_id("fuguoai_family_02", "userA")
    p = rp(derived, "fuguoai_family_02")
    assert p != vp._REGISTRY_PATH and derived.replace("-", "_")[:80] in p
    ok("registry_path_for：默认组历史文件、派生组独立文件")


def _cfg(multi=True):
    return {"voiceprint": {
        "provider": "tencent",
        "secret_id": "AKID_X", "secret_key": "X",
        "group_id": "fuguoai_family_02",
        "multi_tenant": {"enabled": multi},
    }}


def test_provider_isolation_on():
    vp._provider_cache.clear()
    cfg = _cfg(True)
    p0 = vp.get_voiceprint_provider(cfg, user_id="")
    pa = vp.get_voiceprint_provider(cfg, user_id="userA")
    pb = vp.get_voiceprint_provider(cfg, user_id="userB")
    pa2 = vp.get_voiceprint_provider(cfg, user_id="userA")
    assert p0.group_id == "fuguoai_family_02"
    assert pa.group_id != pb.group_id
    assert pa is pa2, "同用户应复用单例"
    assert pa is not pb and pa is not p0
    assert pa.registry_path != pb.registry_path
    ok("多租户开：每用户独立 group/单例/注册表，同用户复用")


def test_provider_isolation_off():
    vp._provider_cache.clear()
    cfg = _cfg(False)
    pa = vp.get_voiceprint_provider(cfg, user_id="userA")
    pb = vp.get_voiceprint_provider(cfg, user_id="userB")
    assert pa is pb and pa.group_id == "fuguoai_family_02", "关闭时应退化单 group"
    ok("多租户关：退化历史单 group（兼容存量）")


def test_device_owner_lookup_and_cache():
    # 造一个 device_binding 表（用模块当前 _DATA_DIR，pytest 混跑时可能不是 _TMP）
    db = os.path.join(vp._DATA_DIR, "device_agent.db")
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE IF NOT EXISTS device_binding (device_id TEXT, user_id TEXT)")
    conn.execute("INSERT INTO device_binding VALUES (?,?)", ("dev_1", "userA"))
    conn.commit()
    conn.close()
    vp._device_owner_cache.clear()
    assert vp.get_user_for_device("dev_1") == "userA"
    assert vp.get_user_for_device("dev_unknown") == ""
    assert vp.get_user_for_device("") == ""
    # 缓存命中：删表后仍返回缓存值
    conn = sqlite3.connect(db)
    conn.execute("DELETE FROM device_binding")
    conn.commit()
    conn.close()
    assert vp.get_user_for_device("dev_1") == "userA", "TTL 内应走缓存"
    ok("device→user 归属查询 + TTL 缓存")


def test_registry_isolation_roundtrip():
    vp._provider_cache.clear()
    cfg = _cfg(True)
    pa = vp.get_voiceprint_provider(cfg, user_id="userA")
    pa.speakers = [{"voiceprint_id": "vp_a", "name": "爸爸A", "created_at": "t"}]
    pa._save_registry()
    pb = vp.get_voiceprint_provider(cfg, user_id="userB")
    assert pb.speakers == [], "B 用户不应看到 A 的声纹"
    assert os.path.exists(pa.registry_path), "A 的注册表应落盘"
    assert pa.registry_path != pb.registry_path
    ok("注册表按用户文件隔离：B 读不到 A 的声纹")


def main():
    print("=== 多用户声纹隔离验证 ===")
    try:
        test_derive_group_id()
        test_registry_path()
        test_provider_isolation_on()
        test_provider_isolation_off()
        test_device_owner_lookup_and_cache()
        test_registry_isolation_roundtrip()
    except AssertionError as e:
        print(f"\nFAIL ❌ (after {PASS} checks): {e}")
        return 1
    print(f"\nALL {PASS} CHECKS PASS ✅ (voiceprint multi-tenant)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
