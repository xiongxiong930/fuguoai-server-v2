# -*- coding: utf-8 -*-
"""设备归属固定路由（双活入口分流的数据底座）。

目的
----
每个 device_id 固定归属到一个节点（home node）。设备 WS / OTA 入口据此把
设备稳定落到同一节点，避免「小程序在 159 查、设备在 canary 连」这种
内存态漂移（在线会话、对讲、下行消息都在进程内）。

设计
----
- 归属记录在 ``device_node_affinity`` 表，由 node_sync 双向同步，两台一致。
- TTL：归属带 updated_at，超过 affinity.ttl_seconds 视为过期，可被重新分配；
  设备在线时由 WS 层定期续期（touch），断电/离线自然过期，避免永久钉死。
- 容量感知分配：从配置的 nodes[].capacity_url 拉 /capacity，
  按 accepting + 负载率打分，选最空且健康的节点；全部失败时回退到本地节点。
- 开关：affinity.enabled 默认 false。关闭时 resolve/assign 全部 no-op，
  现网行为零变化；入口/OTA 只在开关打开时才读归属。

用法（均由 HTTP 端点暴露，见 api/affinity_routes.py）：
    resolve(device_id) -> node_id | None
    assign(device_id, reason) -> node_id | None
    touch(device_id) -> bool
    release(device_id) -> bool
"""
from __future__ import annotations

import os
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional

from fuguoai_config.config_loader import get_project_dir

from fuguoai_core.utils.node_sync_store import get_node_sync_store

_DATA_DIR = get_project_dir() + "data"
_DB_PATH = _DATA_DIR + "/device_agent.db"

_LOCAL = threading.local()


def _conn() -> sqlite3.Connection:
    c = getattr(_LOCAL, "conn", None)
    if c is None:
        os.makedirs(_DATA_DIR, exist_ok=True)
        c = sqlite3.connect(_DB_PATH, timeout=5, check_same_thread=False)
        c.row_factory = sqlite3.Row
        # 兜底建表：不依赖 node_sync_store.init() 的调用顺序。
        # 表结构与 node_sync_store.init 保持一致（同一张表，幂等）。
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS device_node_affinity (
                device_id TEXT PRIMARY KEY,
                node_id TEXT NOT NULL,
                pinned INTEGER NOT NULL DEFAULT 0,
                reason TEXT DEFAULT '',
                updated_at INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        c.commit()
        _LOCAL.conn = c
    return c


def _cfg() -> dict:
    try:
        from fuguoai_core.utils.config_holder import get_config

        return get_config() or {}
    except Exception:
        return {}


def _affinity_cfg() -> dict:
    return (_cfg().get("affinity") or {})


def enabled() -> bool:
    return bool(_affinity_cfg().get("enabled", False))


def local_node_id() -> str:
    env_id = (os.environ.get("FUGUOAI_NODE_ID") or "").strip()
    if env_id:
        return env_id
    cfg_id = str(_affinity_cfg().get("node_id") or "").strip()
    if cfg_id:
        return cfg_id
    return get_node_sync_store().node_id()


def _ttl() -> int:
    try:
        return max(60, int(_affinity_cfg().get("ttl_seconds", 86400)))
    except (TypeError, ValueError):
        return 86400


def _now_ms() -> int:
    return int(time.time() * 1000)


# ---------------- 归属读写 ----------------
def resolve(device_id: str) -> Optional[str]:
    """返回设备的归属节点；不存在/过期/未开启均返回 None。"""
    if not enabled() or not device_id:
        return None
    try:
        row = _conn().execute(
            "SELECT node_id, updated_at FROM device_node_affinity WHERE device_id=?",
            (str(device_id),),
        ).fetchone()
    except sqlite3.Error:
        return None
    if not row:
        return None
    if _now_ms() - int(row["updated_at"] or 0) > _ttl() * 1000:
        return None
    return str(row["node_id"])


def _write(device_id: str, node_id: str, reason: str, pinned: int = 1) -> bool:
    try:
        _conn().execute(
            """
            INSERT INTO device_node_affinity(device_id, node_id, pinned, reason, updated_at)
            VALUES(?, ?, ?, ?, ?)
            ON CONFLICT(device_id) DO UPDATE SET
                node_id=excluded.node_id, pinned=excluded.pinned,
                reason=excluded.reason, updated_at=excluded.updated_at
            """,
            (str(device_id), str(node_id), int(pinned), str(reason or ""), _now_ms()),
        )
        _conn().commit()
        return True
    except sqlite3.Error:
        return False


def touch(device_id: str) -> bool:
    """在线续期：仅当已有归属时刷新 updated_at，不新建归属。"""
    if not enabled() or not device_id:
        return False
    try:
        cur = _conn().execute(
            "UPDATE device_node_affinity SET updated_at=? WHERE device_id=?",
            (_now_ms(), str(device_id)),
        )
        _conn().commit()
        return cur.rowcount > 0
    except sqlite3.Error:
        return False


def release(device_id: str, reason: str = "manual") -> bool:
    """解绑归属（节点故障/手动迁移）。删除会经 node_sync 传播到对端。"""
    if not device_id:
        return False
    try:
        cur = _conn().execute(
            "DELETE FROM device_node_affinity WHERE device_id=?", (str(device_id),)
        )
        _conn().commit()
        return cur.rowcount > 0
    except sqlite3.Error:
        return False


# ---------------- 容量感知分配 ----------------
def _capacity_of(node: dict) -> dict:
    """拉单个节点的 /capacity；失败返回不可接新连接的降级值。"""
    import json
    import urllib.request

    url = str(node.get("capacity_url") or "").strip()
    default = {"accepting": False, "active_sessions": 0, "max_active_sessions": 1,
               "node_id": str(node.get("node_id") or ""), "reachable": False}
    if not url:
        return default
    try:
        with urllib.request.urlopen(url, timeout=3) as resp:
            body = json.loads(resp.read().decode("utf-8", "replace"))
        body["reachable"] = True
        return body
    except Exception:
        return default


def _local_capacity(node: dict) -> dict:
    """本地节点容量：直接读进程内 METRICS / 熔断器，不经 HTTP 自请求。

    在 OTA 请求处理线程里同步 GET 本机 /capacity，会与自身 HTTP server 抢
    worker；并发高时自请求超时 → 本地被误判 unreachable → 新设备全被分到对端。
    这里用与 /capacity 完全相同的判据，就地读取，杜绝该死锁。
    """
    active = 0.0
    try:
        from fuguoai_core.utils.metrics import METRICS

        gauges = METRICS.snapshot_gauges()
        for val in gauges.get("fuguoai_ws_connections_active", {}).values():
            active += float(val)
    except Exception:
        active = 0.0
    any_open = False
    try:
        from fuguoai_core.utils.circuit_breaker import all_breakers

        any_open = any(
            cb.snapshot().get("state") == "open" for cb in all_breakers()
        )
    except Exception:
        pass
    cap_cfg = _cfg().get("capacity") or {}
    try:
        max_active = int(cap_cfg.get("max_active_sessions", 80))
    except (TypeError, ValueError):
        max_active = 80
    return {
        "accepting": (not any_open) and int(active) < max_active,
        "active_sessions": int(active),
        "max_active_sessions": max_active,
        "reachable": True,
    }


def capacity_snapshot() -> List[dict]:
    """返回所有配置节点的容量快照（含本地），用于决策与观测。"""
    cfg = _affinity_cfg()
    nodes = cfg.get("nodes") or []
    local = local_node_id()
    out: List[dict] = []
    for n in nodes:
        if not isinstance(n, dict):
            continue
        nid = str(n.get("node_id") or "")
        # 本地节点用进程内读数，对端才走 HTTP；避免自请求超时误判。
        snap = _local_capacity(n) if nid == local else _capacity_of(n)
        out.append({
            "node_id": nid or str(snap.get("node_id") or ""),
            "ws_url": str(n.get("ws_url") or ""),
            "accepting": bool(snap.get("accepting", False)),
            "active_sessions": int(snap.get("active_sessions", 0) or 0),
            "max_active_sessions": int(snap.get("max_active_sessions", 1) or 1),
            "reachable": bool(snap.get("reachable", False)),
        })
    return out


def pick_node(device_id: str) -> Optional[dict]:
    """按容量选一个节点：优先健康可接入、负载率最低；全失败回退本地。"""
    configured = capacity_snapshot()
    local = local_node_id()
    healthy = [n for n in configured if n["accepting"] and n["reachable"]]
    if healthy:
        def score(n: dict):
            ratio = n["active_sessions"] / max(1, n["max_active_sessions"])
            # 同负载时优先本地，减少跨机代理
            return (round(ratio, 4), 0 if n["node_id"] == local else 1)
        return sorted(healthy, key=score)[0]
    # 无可用节点：回退到本地（零配置时至少能落一个地址）
    if configured:
        for n in configured:
            if n["node_id"] == local:
                return n
        return configured[0]
    return {"node_id": local, "ws_url": str(_affinity_cfg().get("ws_url") or ""),
            "accepting": True, "active_sessions": 0,
            "max_active_sessions": 0, "reachable": True}


def assign(device_id: str, reason: str = "first_connect") -> Optional[dict]:
    """为设备分配归属节点。已有未过期归属则直接返回，不重新洗牌。"""
    if not enabled() or not device_id:
        return None
    existing = resolve(device_id)
    snapshot = capacity_snapshot()
    by_id = {n["node_id"]: n for n in snapshot}
    if existing:
        node = by_id.get(existing)
        if node:
            return node
        return {"node_id": existing, "ws_url": "", "accepting": True,
                "active_sessions": 0, "max_active_sessions": 0, "reachable": True}
    node = pick_node(device_id)
    if not node:
        return None
    _write(device_id, node["node_id"], reason)
    node = dict(node)
    node["reason"] = reason
    node["assigned"] = True
    return node


def ws_url_for(device_id: str) -> Optional[str]:
    """入口/OTA 用：返回设备应连的 WS 地址。归属未开启返回 None（走原逻辑）。"""
    node = assign(device_id, reason="ota_resolve") if enabled() else None
    if not node:
        return None
    return node.get("ws_url") or None


def status(device_id: Optional[str] = None) -> dict:
    out: Dict[str, Any] = {
        "enabled": enabled(),
        "local_node_id": local_node_id(),
        "ttl_seconds": _ttl(),
        "nodes": capacity_snapshot(),
    }
    if device_id:
        row = _conn().execute(
            "SELECT * FROM device_node_affinity WHERE device_id=?", (str(device_id),)
        ).fetchone()
        out["device"] = ({
            "device_id": row["device_id"], "node_id": row["node_id"],
            "pinned": int(row["pinned"]), "reason": row["reason"],
            "updated_at": int(row["updated_at"]),
            "expired": (_now_ms() - int(row["updated_at"] or 0)) > _ttl() * 1000,
        } if row else None)
    return out
