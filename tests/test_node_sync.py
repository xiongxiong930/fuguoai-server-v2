#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""双活节点增量同步回归测试。

覆盖：
  - 触发器记录 INSERT / UPDATE / DELETE
  - A→B 应用后不产生回声 changelog
  - B 后写覆盖 A 旧值（LWW）
  - 复合主键 family_members 同步
  - 对端游标持久化
  - 路由模块可注册
用法：python3 tests/test_node_sync.py
"""
import os
import sqlite3
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fuguoai_core.utils.node_sync_store import NodeSyncStore

SCHEMA = """
CREATE TABLE device_binding (device_id TEXT PRIMARY KEY, user_id TEXT, device_name TEXT, last_seen INTEGER DEFAULT 0);
CREATE TABLE device_agent_config (device_id TEXT PRIMARY KEY, user_id TEXT, voice TEXT, prompt TEXT, updated_at INTEGER);
CREATE TABLE device_tenant_map (device_id TEXT PRIMARY KEY, tenant_id TEXT, updated_at INTEGER);
CREATE TABLE users (openid TEXT PRIMARY KEY, user_id TEXT, updated_at INTEGER);
CREATE TABLE device_bind_tokens (token TEXT PRIMARY KEY, user_id TEXT, used_at INTEGER);
CREATE TABLE device_reminders (rid INTEGER PRIMARY KEY AUTOINCREMENT, device_id TEXT, message TEXT, updated_at INTEGER);
CREATE TABLE device_status (device_id TEXT PRIMARY KEY, battery INTEGER, updated_at INTEGER);
CREATE TABLE families (family_id TEXT PRIMARY KEY, name TEXT, updated_at INTEGER);
CREATE TABLE family_members (family_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT, created_at INTEGER, PRIMARY KEY(family_id,user_id));
CREATE TABLE family_devices (device_id TEXT PRIMARY KEY, family_id TEXT, created_at INTEGER);
CREATE TABLE device_usage (device_id TEXT NOT NULL, session_id TEXT NOT NULL, turn_count INTEGER, start_ts INTEGER, PRIMARY KEY(device_id,session_id));
"""

_results = []


def check(name, cond, detail=""):
    _results.append((name, bool(cond)))
    mark = "PASS" if cond else "FAIL"
    print(f"[{mark}] {name}" + (f"  -- {detail}" if detail else ""))


def make_db(path):
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    conn.commit()
    conn.close()


def main():
    tmp = tempfile.mkdtemp(prefix="node-sync-test-")
    pa = os.path.join(tmp, "a.db")
    pb = os.path.join(tmp, "b.db")
    make_db(pa)
    make_db(pb)

    a = NodeSyncStore(pa, node_id="node-a")
    b = NodeSyncStore(pb, node_id="node-b")
    check("A 初始化返回节点 ID", a.init() == "node-a")
    check("B 初始化返回节点 ID", b.init() == "node-b")

    ca = sqlite3.connect(pa)
    ca.execute("INSERT INTO device_binding VALUES('d1','u1','小熊',100)")
    ca.execute("INSERT INTO device_agent_config VALUES('d1','u1','402001','你好',100)")
    ca.execute("INSERT INTO family_members VALUES('f1','u1','owner',100)")
    ca.commit()

    changes = a.get_changes()["changes"]
    by_table = {c["table"]: c for c in changes}
    check("INSERT 被记录", "device_binding" in by_table and by_table["device_binding"]["op"] == "upsert", str(list(by_table)))
    check("复合主键编码正确", by_table.get("family_members", {}).get("pk") == ["f1", "u1"], str(by_table.get("family_members")))

    res = b.apply_changes(changes)
    check("A→B 全量应用", res["applied"] == len(changes) and not res["errors"], str(res))
    echo = b.get_changes()["changes"]
    check("应用不产生回声", not echo, str(echo))

    cb = sqlite3.connect(pb)
    cb.execute("UPDATE device_agent_config SET voice='403000', updated_at=200 WHERE device_id='d1'")
    cb.commit()
    cb.close()
    back = b.get_changes(exclude_node="node-a")["changes"]
    check("B 后写被捕获", len(back) == 1 and back[0]["table"] == "device_agent_config", str(back))
    res = a.apply_changes(back)
    check("B→A LWW 覆盖旧值", res["applied"] == 1, str(res))
    row = ca.execute("SELECT voice FROM device_agent_config WHERE device_id='d1'").fetchone()
    check("A 音色已更新", row and row[0] == "403000", str(row))

    old = [{"table": "device_agent_config", "pk": ["d1"], "op": "upsert",
            "ts": 1, "node_id": "node-b",
            "row": {"device_id": "d1", "user_id": "u1", "voice": "402001",
                    "prompt": "旧", "updated_at": 50}}]
    res = b.apply_changes(old)
    check("旧时间戳被跳过", res["applied"] == 0 and res["conflicts"] == 1, str(res))

    ca.execute("DELETE FROM device_binding WHERE device_id='d1'")
    ca.commit()
    dchg = a.get_changes(exclude_node="node-b")["changes"]
    b.apply_changes(dchg)
    cb = sqlite3.connect(pb)
    left = cb.execute("SELECT COUNT(*) FROM device_binding WHERE device_id='d1'").fetchone()[0]
    cb.close()
    check("DELETE 传播到对端", left == 0, f"left={left}")

    check("游标写入", b.set_cursor("node-a", 123) == 123)
    check("游标读取", b.get_cursor("node-a") == 123)
    check("未知对端游标为 0", b.get_cursor("node-x") == 0)

    seeded = a.seed_all()
    check("存量播种", seeded["total"] >= 2, str(seeded))

    from aiohttp import web
    from fuguoai_core.api.node_sync_routes import register
    app = web.Application()
    register(app)
    paths = {r.resource.canonical for r in app.router.routes()}
    check("同步路由已注册", {"/api/v1/node-sync/changes", "/api/v1/node-sync/status", "/api/v1/node-sync/seed"} <= paths, str(sorted(paths)))

    ca.close()
    failed = [n for n, ok in _results if not ok]
    if failed:
        print(f"\n❌ {len(failed)} 个用例失败: {failed}")
        sys.exit(1)
    print(f"\n✅ 全部 {len(_results)} 个 node-sync 用例通过")


if __name__ == "__main__":
    main()
