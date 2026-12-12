#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""设备归属固定路由回归测试。

覆盖：
  - 默认关闭时 resolve/assign/ws_url 全部 no-op（现网零行为变化）
  - 开启后按容量选最空且健康的节点
  - 已有归属不重新洗牌（幂等）
  - TTL 过期后可重分配
  - release 删除归属
  - 归属表纳入 node_sync 同步并传播
  - 路由注册
用法：python3 tests/test_device_affinity.py
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fuguoai_core.utils import device_affinity as aff
from fuguoai_core.utils.node_sync_store import NodeSyncStore, SYNC_TABLES

_results = []


def check(name, cond, detail=""):
    _results.append((name, bool(cond)))
    mark = "PASS" if cond else "FAIL"
    print(f"[{mark}] {name}" + (f"  -- {detail}" if detail else ""))


def main():
    # 用独立 db，避免碰用户数据
    tmp = tempfile.mkdtemp(prefix="affinity-test-")
    aff._DB_PATH = os.path.join(tmp, "device_agent.db")
    aff._DATA_DIR = tmp
    aff._LOCAL.conn = None

    # 关掉 node_sync_store 依赖：assign 里只有 resolve→capacity_snapshot→_write，
    # capacity_snapshot 读配置；我们 monkeypatch 配置和容量。
    aff.get_node_sync_store = lambda: type("S", (), {"node_id": lambda s: "node-local"})()

    check("归属表纳入同步清单", "device_node_affinity" in SYNC_TABLES)

    # 1) 默认关闭
    aff._cfg = lambda: {}
    check("默认关闭", aff.enabled() is False)
    check("关闭时 resolve=None", aff.resolve("D1") is None)
    check("关闭时 assign=None", aff.assign("D1") is None)
    check("关闭时 ws_url=None", aff.ws_url_for("D1") is None)

    # 2) 开启 + 两台节点容量（node-b 更空）
    nodes = [
        {"node_id": "node-a", "ws_url": "ws://a:8000/", "capacity_url": "http://x/a",
         "active_sessions": 40, "max_active_sessions": 50, "accepting": True, "reachable": True},
        {"node_id": "node-b", "ws_url": "ws://b:8000/", "capacity_url": "http://x/b",
         "active_sessions": 5, "max_active_sessions": 50, "accepting": True, "reachable": True},
    ]
    aff._cfg = lambda: {"affinity": {
        "enabled": True, "node_id": "node-a", "ttl_seconds": 86400, "nodes": nodes,
    }}
    aff._capacity_of = lambda n: {
        "accepting": n.get("accepting", True),
        "active_sessions": n.get("active_sessions", 0),
        "max_active_sessions": n.get("max_active_sessions", 50),
        "reachable": True,
    }
    aff._local_capacity = aff._capacity_of

    node = aff.assign("D1", "test_first")
    check("选最空节点 node-b", node and node["node_id"] == "node-b", str(node))
    check("返回对应 ws_url", node and node["ws_url"] == "ws://b:8000/", str(node))
    check("标记为新分配", node and node.get("assigned") is True)

    # 3) 幂等：再分配不洗牌
    node2 = aff.assign("D1", "test_again")
    check("已有归属不洗牌", node2 and node2["node_id"] == "node-b", str(node2))
    check("已归属不带 assigned", node2 and not node2.get("assigned"), str(node2))
    check("resolve 命中", aff.resolve("D1") == "node-b")

    # 4) 全部满载/不可达 → 回退本地 node-a
    _dead = lambda n: {"accepting": False, "active_sessions": 99,
                       "max_active_sessions": 100, "reachable": False}
    aff._capacity_of = _dead
    aff._local_capacity = _dead
    node3 = aff.assign("D2", "test_fallback")
    check("全失败回退本地", node3 and node3["node_id"] == "node-a", str(node3))

    # 5) TTL 过期可重分配
    def _cap(n):
        return {
            "accepting": n.get("accepting", True),
            "active_sessions": n.get("active_sessions", 0),
            "max_active_sessions": n.get("max_active_sessions", 50), "reachable": True,
        }
    aff._capacity_of = _cap
    aff._local_capacity = _cap
    aff._conn().execute(
        "UPDATE device_node_affinity SET updated_at=? WHERE device_id='D1'",
        (aff._now_ms() - 90000 * 1000,),
    )
    aff._conn().commit()
    check("TTL 过期 resolve=None", aff.resolve("D1") is None)
    node4 = aff.assign("D1", "test_reassign")
    check("过期后重分配", node4 and node4["node_id"] == "node-b", str(node4))

    # 6) touch 续期
    check("touch 命中", aff.touch("D1") is True)
    fresh = aff.status("D1")["device"]
    check("续期后未过期", fresh and fresh["expired"] is False, str(fresh))
    check("touch 未知设备 False", aff.touch("NOPE") is False)

    # 7) release
    check("release 成功", aff.release("D1") is True)
    check("release 后 resolve=None", aff.resolve("D1") is None)

    # 8) 归属表经 node_sync 同步（用同步 store 真跑一次）
    import sqlite3
    sync_schema = open(os.path.join(os.path.dirname(__file__), "..", "tests", "test_node_sync.py")).read()
    # 直接构造最小两库验证归属表被 changelog 捕获
    from fuguoai_core.utils.node_sync_store import NodeSyncStore
    pa = os.path.join(tmp, "a.db")
    pb = os.path.join(tmp, "b.db")
    schema = """
    CREATE TABLE device_binding (device_id TEXT PRIMARY KEY, user_id TEXT, device_name TEXT, last_seen INTEGER);
    CREATE TABLE device_agent_config (device_id TEXT PRIMARY KEY, voice TEXT, updated_at INTEGER);
    CREATE TABLE device_tenant_map (device_id TEXT PRIMARY KEY, tenant_id TEXT, updated_at INTEGER);
    CREATE TABLE users (openid TEXT PRIMARY KEY, user_id TEXT, updated_at INTEGER);
    CREATE TABLE device_bind_tokens (token TEXT PRIMARY KEY, user_id TEXT, used_at INTEGER);
    CREATE TABLE device_reminders (rid INTEGER PRIMARY KEY, device_id TEXT, message TEXT, updated_at INTEGER);
    CREATE TABLE device_status (device_id TEXT PRIMARY KEY, battery INTEGER, updated_at INTEGER);
    CREATE TABLE families (family_id TEXT PRIMARY KEY, name TEXT, updated_at INTEGER);
    CREATE TABLE family_members (family_id TEXT, user_id TEXT, role TEXT, created_at INTEGER, PRIMARY KEY(family_id,user_id));
    CREATE TABLE family_devices (device_id TEXT PRIMARY KEY, family_id TEXT, created_at INTEGER);
    CREATE TABLE device_usage (device_id TEXT, session_id TEXT, turn_count INTEGER, start_ts INTEGER, PRIMARY KEY(device_id,session_id));
    """
    for p in (pa, pb):
        c = sqlite3.connect(p); c.executescript(schema); c.commit(); c.close()
    sa = NodeSyncStore(pa, "na"); sa.init()
    sb = NodeSyncStore(pb, "nb"); sb.init()
    ca = sqlite3.connect(pa)
    ca.execute("INSERT INTO device_node_affinity VALUES('D9','node-b',1,'test',123)")
    ca.commit()
    aff_changes = [c for c in sa.get_changes()["changes"] if c["table"] == "device_node_affinity"]
    check("归属写入被 changelog 捕获", len(aff_changes) == 1 and aff_changes[0]["pk"] == ["D9"], str(aff_changes))
    res = sb.apply_changes(sa.get_changes()["changes"])
    cb = sqlite3.connect(pb)
    row = cb.execute("SELECT node_id FROM device_node_affinity WHERE device_id='D9'").fetchone()
    check("归属传播到对端", row and row[0] == "node-b", f"row={row} res={res}")
    ca.close(); cb.close()

    # 9) 路由注册
    from aiohttp import web
    from fuguoai_core.api.affinity_routes import register
    app = web.Application()
    register(app)
    paths = {r.resource.canonical for r in app.router.routes()}
    check("归属路由已注册",
          "/api/v1/affinity/status" in paths and "/api/v1/affinity/{device_id}/assign" in paths,
          str(sorted(paths)))

    failed = [n for n, ok in _results if not ok]
    if failed:
        print(f"\n❌ {len(failed)} 个用例失败: {failed}")
        sys.exit(1)
    print(f"\n✅ 全部 {len(_results)} 个 affinity 用例通过")


if __name__ == "__main__":
    main()
