# -*- coding: utf-8 -*-
"""双活节点间增量数据同步底座。

设计要点
--------
- 不改现有业务写库代码：用 SQLite 触发器记录 11 张设备/用户域表的增删改。
- changelog 只记 ``table_name / pk / op / ts / node_id``，不记整行；
  导出时再读当前行，避免删除/更新时冗余大对象。
- 采用最后写入优先（LWW）：按 ``ts`` 比较，时间相同按规范化行哈希做确定性裁决。
- 同步应用时关闭触发器，避免 A→B 后再 B→A 形成回声循环。
- 复合主键用 SQLite ``json_array`` 编码，应用侧再解析回参数列表。

同步表按域覆盖：
    绑定 / 用户 / 租户 / 配置 / 提醒 / 家庭 / 电量 / 用量
"""
from __future__ import annotations

import hashlib
import json
import os
import socket
import sqlite3
import threading
from typing import Any, Dict, Iterable, List, Optional, Tuple

from fuguoai_config.config_loader import get_project_dir

# table -> primary key columns（顺序参与 pk 编码，勿随意调整）
SYNC_TABLES: Dict[str, Tuple[str, ...]] = {
    "device_binding": ("device_id",),
    "device_agent_config": ("device_id",),
    "device_tenant_map": ("device_id",),
    "users": ("openid",),
    "device_bind_tokens": ("token",),
    "device_reminders": ("rid",),
    "device_status": ("device_id",),
    "families": ("family_id",),
    "family_members": ("family_id", "user_id"),
    "family_devices": ("device_id",),
    "device_usage": ("device_id", "session_id"),
    # 设备归属固定路由：device_id -> home node。随 node_sync 双向同步，
    # 入口/OTA 据此把设备稳定落到同一节点，避免内存态（在线会话/对讲）漂移。
    "device_node_affinity": ("device_id",),
}

_DELETED_HASH = "__deleted__"

# 毫秒级时间戳：秒级在同一秒内多次写入无法用 LWW 判定先后。
_TS_SQL = (
    "(CAST(strftime('%s','now') AS INTEGER)*1000 "
    "+ CAST(substr(strftime('%f','now'),4,3) AS INTEGER))"
)


def _quote_ident(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _sql_literal(value: Any) -> str:
    """SQLite 字面量；CREATE TRIGGER 内不允许 ? 参数，只能内联。"""
    return "'" + str(value).replace("'", "''") + "'"


def _row_hash(row: Optional[Dict[str, Any]]) -> str:
    if row is None:
        return _DELETED_HASH
    canonical = json.dumps(row, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _pk_to_json(pk: Iterable[Any]) -> str:
    return json.dumps(list(pk), ensure_ascii=False, separators=(",", ":"))


def _parse_pk(raw: Any) -> List[Any]:
    if isinstance(raw, list):
        return raw
    if isinstance(raw, tuple):
        return list(raw)
    text = str(raw or "")
    if text.startswith("["):
        try:
            val = json.loads(text)
            if isinstance(val, list):
                return val
        except Exception:
            pass
    # 兼容早期 SQLite json_array 输出异常时的单值回退
    return [text]


class NodeSyncStore:
    """节点同步存储层；每个进程一个实例即可，内部连接按线程独立。"""

    def __init__(self, db_path: Optional[str] = None, node_id: Optional[str] = None):
        root = get_project_dir()
        self.db_path = db_path or (root + "data/device_agent.db")
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        self._node_id_override = node_id
        self._local = threading.local()

    # ---------------- 连接与初始化 ----------------
    def _connect(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(
                self.db_path,
                timeout=10,
                check_same_thread=False,
                isolation_level=None,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=10000")
            self._local.conn = conn
        return conn

    def _resolve_node_id(self) -> str:
        if self._node_id_override:
            return str(self._node_id_override)
        env_id = (os.environ.get("FUGUOAI_NODE_ID") or "").strip()
        if env_id:
            return env_id
        try:
            from fuguoai_core.utils.config_holder import get_config

            cfg = get_config() or {}
            cfg_id = ((cfg.get("node_sync") or {}).get("node_id") or "").strip()
            if cfg_id:
                return cfg_id
        except Exception:
            pass
        return socket.gethostname()

    def init(self) -> str:
        conn = self._connect()
        node_id = self._resolve_node_id()
        conn.execute("BEGIN IMMEDIATE")
        try:
            # 业务表兜底建表：device_node_affinity 由归属路由模块引入，
            # 必须在 _install_triggers 之前存在，否则触发器建不上。
            conn.execute(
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
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS node_sync_state (
                    id INTEGER PRIMARY KEY CHECK(id=1),
                    node_id TEXT NOT NULL,
                    cursor INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS node_sync_control (
                    id INTEGER PRIMARY KEY CHECK(id=1),
                    suppress INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            conn.execute(
                f"""
                CREATE TABLE IF NOT EXISTS node_sync_changelog (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    table_name TEXT NOT NULL,
                    pk TEXT NOT NULL,
                    op TEXT NOT NULL,
                    ts INTEGER NOT NULL,
                    node_id TEXT NOT NULL,
                    created_at INTEGER NOT NULL DEFAULT {_TS_SQL}
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_node_sync_changelog_id "
                "ON node_sync_changelog(id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_node_sync_changelog_row "
                "ON node_sync_changelog(table_name, pk, id)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS node_sync_applied (
                    table_name TEXT NOT NULL,
                    pk TEXT NOT NULL,
                    ts INTEGER NOT NULL,
                    hash TEXT NOT NULL,
                    PRIMARY KEY(table_name, pk)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS node_sync_cursors (
                    peer_node_id TEXT PRIMARY KEY,
                    cursor INTEGER NOT NULL DEFAULT 0,
                    updated_at INTEGER NOT NULL
                )
                """
            )
            conn.execute(
                "INSERT OR IGNORE INTO node_sync_state(id, node_id, cursor) VALUES(1, ?, 0)",
                (node_id,),
            )
            conn.execute("UPDATE node_sync_state SET node_id=? WHERE id=1", (node_id,))
            conn.execute("INSERT OR IGNORE INTO node_sync_control(id, suppress) VALUES(1, 0)")
            conn.execute("UPDATE node_sync_control SET suppress=0 WHERE id=1")
            self._install_triggers(conn)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return node_id

    def _install_triggers(self, conn: sqlite3.Connection) -> None:
        existing = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        for table, pk_cols in SYNC_TABLES.items():
            if table not in existing:
                continue
            for suffix, event, alias, op in (
                ("ai", "INSERT", "NEW", "upsert"),
                ("au", "UPDATE", "NEW", "upsert"),
                ("ad", "DELETE", "OLD", "delete"),
            ):
                pk_expr = "json_array({})".format(
                    ", ".join(f"{alias}.{_quote_ident(c)}" for c in pk_cols)
                )
                trigger = f"nsc_{table}_{suffix}"
                conn.execute(f"DROP TRIGGER IF EXISTS {_quote_ident(trigger)}")
                conn.execute(
                    f"""
                    CREATE TRIGGER {_quote_ident(trigger)}
                    AFTER {event} ON {_quote_ident(table)}
                    WHEN (SELECT suppress FROM node_sync_control WHERE id=1)=0
                    BEGIN
                        INSERT INTO node_sync_changelog(table_name, pk, op, ts, node_id)
                        VALUES({_sql_literal(table)}, {pk_expr}, {_sql_literal(op)},
                               {_TS_SQL},
                               (SELECT node_id FROM node_sync_state WHERE id=1));
                    END
                    """
                )

    # ---------------- 基础读取 ----------------
    def node_id(self) -> str:
        row = self._connect().execute(
            "SELECT node_id FROM node_sync_state WHERE id=1"
        ).fetchone()
        return str(row["node_id"]) if row else self._resolve_node_id()

    def _table_columns(self, conn: sqlite3.Connection, table: str) -> List[str]:
        return [
            str(r["name"])
            for r in conn.execute(
                f"PRAGMA table_info({_quote_ident(table)})"
            ).fetchall()
        ]

    def _read_row(self, conn: sqlite3.Connection, table: str, pk: List[Any]) -> Optional[Dict[str, Any]]:
        pk_cols = SYNC_TABLES.get(table)
        if not pk_cols or len(pk) != len(pk_cols):
            return None
        where = " AND ".join(f"{_quote_ident(c)}=?" for c in pk_cols)
        row = conn.execute(
            f"SELECT * FROM {_quote_ident(table)} WHERE {where}", tuple(pk)
        ).fetchone()
        return dict(row) if row else None

    # ---------------- 导出 ----------------
    def get_changes(
        self,
        since: int = 0,
        limit: int = 1000,
        exclude_node: Optional[str] = None,
    ) -> Dict[str, Any]:
        conn = self._connect()
        limit = max(1, min(int(limit or 1000), 5000))
        sql = (
            "SELECT id, table_name, pk, op, ts, node_id FROM node_sync_changelog "
            "WHERE id>?"
        )
        params: List[Any] = [int(since or 0)]
        if exclude_node:
            sql += " AND node_id<>?"
            params.append(exclude_node)
        sql += " ORDER BY id LIMIT ?"
        params.append(limit)

        changes = []
        max_id = int(since or 0)
        for item in conn.execute(sql, tuple(params)).fetchall():
            max_id = max(max_id, int(item["id"]))
            table = str(item["table_name"])
            pk = _parse_pk(item["pk"])
            row = self._read_row(conn, table, pk) if item["op"] != "delete" else None
            op = "delete" if row is None else str(item["op"])
            changes.append(
                {
                    "id": int(item["id"]),
                    "table": table,
                    "pk": pk,
                    "op": op,
                    "ts": int(item["ts"]),
                    "node_id": str(item["node_id"]),
                    "row": row,
                }
            )
        return {
            "node_id": self.node_id(),
            "cursor": max_id,
            "changes": changes,
            "count": len(changes),
        }

    def pending_count(self, exclude_node: Optional[str] = None) -> int:
        conn = self._connect()
        sql = "SELECT COUNT(*) AS n FROM node_sync_changelog WHERE 1=1"
        params: List[Any] = []
        if exclude_node:
            sql += " AND node_id<>?"
            params.append(exclude_node)
        row = conn.execute(sql, tuple(params)).fetchone()
        return int(row["n"]) if row else 0

    def seed_all(self) -> Dict[str, Any]:
        """一次性把当前存量行写入 changelog。

        触发器只在安装之后生效，双活首启必须先把两边存量纳入增量队列，
        否则历史绑定/配置分叉永远不会被同步。重复调用安全：
        已存在同 table/pk 的旧 changelog 不删除，但 LWW 会按最新 ts 裁决。
        """
        conn = self._connect()
        node_id = self.node_id()
        counts: Dict[str, int] = {}
        conn.execute("BEGIN IMMEDIATE")
        try:
            for table, pk_cols in SYNC_TABLES.items():
                if not conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                    (table,),
                ).fetchone():
                    continue
                pk_expr = "json_array({})".format(
                    ", ".join(_quote_ident(c) for c in pk_cols)
                )
                before = conn.execute(
                    "SELECT COUNT(*) FROM node_sync_changelog"
                ).fetchone()[0]
                conn.execute(
                    f"""
                    INSERT INTO node_sync_changelog(table_name, pk, op, ts, node_id)
                    SELECT {_sql_literal(table)}, {pk_expr}, 'upsert', {_TS_SQL}, ?
                    FROM {_quote_ident(table)}
                    """,
                    (node_id,),
                )
                after = conn.execute(
                    "SELECT COUNT(*) FROM node_sync_changelog"
                ).fetchone()[0]
                counts[table] = int(after - before)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return {"node_id": node_id, "seeded": counts, "total": sum(counts.values())}

    # ---------------- 应用 ----------------
    def apply_changes(self, changes: List[Dict[str, Any]]) -> Dict[str, Any]:
        conn = self._connect()
        applied = 0
        skipped = 0
        conflicts = 0
        errors: List[str] = []

        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("UPDATE node_sync_control SET suppress=1 WHERE id=1")
            for change in changes or []:
                try:
                    table = str(change.get("table") or "")
                    pk_cols = SYNC_TABLES.get(table)
                    if not pk_cols:
                        skipped += 1
                        continue
                    pk = _parse_pk(change.get("pk"))
                    if len(pk) != len(pk_cols):
                        skipped += 1
                        continue
                    pk_json = _pk_to_json(pk)
                    op = str(change.get("op") or "upsert")
                    incoming_ts = int(change.get("ts") or 0)
                    incoming_row = change.get("row") if op != "delete" else None
                    incoming_hash = _row_hash(incoming_row)

                    # 本地最新时间取「同步应用记录」与「本地业务写入 changelog」的较大者
                    local_ts = 0
                    a = conn.execute(
                        "SELECT ts FROM node_sync_applied WHERE table_name=? AND pk=?",
                        (table, pk_json),
                    ).fetchone()
                    if a:
                        local_ts = max(local_ts, int(a["ts"]))
                    c = conn.execute(
                        "SELECT MAX(ts) AS ts FROM node_sync_changelog "
                        "WHERE table_name=? AND pk=?",
                        (table, pk_json),
                    ).fetchone()
                    if c and c["ts"] is not None:
                        local_ts = max(local_ts, int(c["ts"]))

                    current = self._read_row(conn, table, pk)
                    current_hash = _row_hash(current)

                    if incoming_ts < local_ts or (
                        incoming_ts == local_ts and incoming_hash <= current_hash
                    ):
                        skipped += 1
                        conflicts += 1
                        continue

                    if op == "delete":
                        where = " AND ".join(
                            f"{_quote_ident(c)}=?" for c in pk_cols
                        )
                        conn.execute(
                            f"DELETE FROM {_quote_ident(table)} WHERE {where}",
                            tuple(pk),
                        )
                    else:
                        if not isinstance(incoming_row, dict):
                            skipped += 1
                            continue
                        cols = self._table_columns(conn, table)
                        use_cols = [c for c in cols if c in incoming_row]
                        if not use_cols:
                            skipped += 1
                            continue
                        col_sql = ", ".join(_quote_ident(c) for c in use_cols)
                        placeholders = ", ".join("?" for _ in use_cols)
                        updates = ", ".join(
                            f"{_quote_ident(c)}=excluded.{_quote_ident(c)}"
                            for c in use_cols
                            if c not in pk_cols
                        )
                        pk_sql = ", ".join(_quote_ident(c) for c in pk_cols)
                        if updates:
                            sql = (
                                f"INSERT INTO {_quote_ident(table)} ({col_sql}) "
                                f"VALUES ({placeholders}) "
                                f"ON CONFLICT({pk_sql}) DO UPDATE SET {updates}"
                            )
                        else:
                            sql = (
                                f"INSERT OR IGNORE INTO {_quote_ident(table)} ({col_sql}) "
                                f"VALUES ({placeholders})"
                            )
                        conn.execute(
                            sql, tuple(incoming_row.get(c) for c in use_cols)
                        )

                    conn.execute(
                        """
                        INSERT INTO node_sync_applied(table_name, pk, ts, hash)
                        VALUES(?, ?, ?, ?)
                        ON CONFLICT(table_name, pk) DO UPDATE SET
                            ts=excluded.ts, hash=excluded.hash
                        """,
                        (table, pk_json, incoming_ts, incoming_hash),
                    )
                    applied += 1
                except Exception as e:
                    skipped += 1
                    errors.append(str(e))

            conn.execute("UPDATE node_sync_control SET suppress=0 WHERE id=1")
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("UPDATE node_sync_control SET suppress=0 WHERE id=1")
            except Exception:
                pass
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise

        return {
            "total": len(changes or []),
            "applied": applied,
            "skipped": skipped,
            "conflicts": conflicts,
            "errors": errors[:20],
        }

    # ---------------- 游标 ----------------
    def get_cursor(self, peer_node_id: str) -> int:
        row = self._connect().execute(
            "SELECT cursor FROM node_sync_cursors WHERE peer_node_id=?",
            (str(peer_node_id),),
        ).fetchone()
        return int(row["cursor"]) if row else 0

    def set_cursor(self, peer_node_id: str, cursor: int) -> int:
        conn = self._connect()
        conn.execute(
            """
            INSERT INTO node_sync_cursors(peer_node_id, cursor, updated_at)
            VALUES(?, ?, strftime('%s','now'))
            ON CONFLICT(peer_node_id) DO UPDATE SET
                cursor=excluded.cursor, updated_at=excluded.updated_at
            """,
            (str(peer_node_id), int(cursor)),
        )
        return int(cursor)

    def status(self) -> Dict[str, Any]:
        conn = self._connect()
        row = conn.execute(
            "SELECT node_id, cursor FROM node_sync_state WHERE id=1"
        ).fetchone()
        return {
            "node_id": str(row["node_id"]) if row else self._resolve_node_id(),
            "tables": sorted(SYNC_TABLES.keys()),
            "pending_changes": self.pending_count(),
        }


_store: Optional[NodeSyncStore] = None


def get_node_sync_store() -> NodeSyncStore:
    global _store
    if _store is None:
        _store = NodeSyncStore()
        _store.init()
    return _store
