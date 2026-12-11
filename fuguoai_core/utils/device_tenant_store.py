"""设备→租户映射存储（绑定时自动落库，对话时 O(1) 读取）。

背景（2026-12-11）：生产 159 是共用后端（造物工坊主小程序 + 和平里 + 天使心），
BrandKB.device_tenant_map 不能设全局 tenant_id（会串味），只能逐设备映射。
旧方案要求手工往 data/.config.yaml 填 device_id → tenant_id，绑定流程完全不写，
导致「用和平里小程序绑定的设备」对话仍走 default 知识库、答非所问。

本存储补上绑定链路：
  1. 小程序领 bind_token 时声明 tenant_id（仅甲方小程序传，主小程序不传）
  2. device_bind_tokens 记录该 tenant_id（见 bind_token_store）
  3. 固件 POST /devices/bind 成功时，把 device_id → tenant_id 写入本表
  4. 对话 resolve_tenant_id 优先查本表，未命中再回退静态 yaml / default

表落在 data/device_agent.db（与 device_binding / device_bind_tokens / agent_config 同库）。
只读缓存 + 写穿：热路径（每轮对话 resolve）只查内存 dict，不碰 SQLite；
写入时同步更新内存与库，重启后从库全量加载。

公开 API：
  get_device_tenant_store().get(device_id) -> str | None
  get_device_tenant_store().set(device_id, tenant_id) -> None
  get_device_tenant_store().all() -> dict
"""
import logging
import os
import sqlite3
import threading
import time

from fuguoai_config.config_loader import get_project_dir

TAG = "device_tenant_store"
logger = logging.getLogger(TAG)

_thread_local = threading.local()
_INSTANCE = None
_INIT_LOCK = threading.Lock()


def get_device_tenant_store() -> "DeviceTenantStore":
    global _INSTANCE
    if _INSTANCE is None:
        with _INIT_LOCK:
            if _INSTANCE is None:
                _INSTANCE = DeviceTenantStore()
    return _INSTANCE


class DeviceTenantStore:
    """device_id → tenant_id 持久化映射；内存缓存热路径零 SQLite。"""

    def __init__(self, db_path: str = None):
        self.db_path = db_path or (get_project_dir() + "data/device_agent.db")
        d = os.path.dirname(self.db_path)
        if d:
            os.makedirs(d, exist_ok=True)
        self._cache_lock = threading.Lock()
        self._cache = {}
        conn = self._connect()
        self._load(conn)

    def _connect(self) -> sqlite3.Connection:
        conn = getattr(_thread_local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.db_path, timeout=5, check_same_thread=False)
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA busy_timeout=5000")
                conn.execute("PRAGMA synchronous=NORMAL")
            except sqlite3.Error:
                pass
            _thread_local.conn = conn
            self._ensure(conn)
        return conn

    @staticmethod
    def _ensure(conn: sqlite3.Connection) -> None:
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS device_tenant_map ("
                "device_id TEXT PRIMARY KEY, tenant_id TEXT, updated_at INTEGER)"
            )
            conn.commit()
        except sqlite3.Error as e:
            logger.error(f"建表 device_tenant_map 失败: {e}")

    def _load(self, conn: sqlite3.Connection) -> None:
        try:
            rows = conn.execute(
                "SELECT device_id, tenant_id FROM device_tenant_map WHERE tenant_id IS NOT NULL"
            ).fetchall()
            with self._cache_lock:
                self._cache = {str(r[0]): str(r[1]) for r in rows if r[0] and r[1]}
            logger.info(f"device_tenant_map 加载 {len(self._cache)} 条")
        except sqlite3.Error as e:
            logger.warning(f"加载 device_tenant_map 失败: {e}")

    def get(self, device_id: str) -> str:
        """返回设备租户；未映射返回空串（由 resolve_tenant_id 决定回退）。"""
        dev = str(device_id or "").strip()
        if not dev:
            return ""
        with self._cache_lock:
            return self._cache.get(dev, "")

    def set(self, device_id: str, tenant_id: str) -> None:
        """写入映射（绑定成功时调用）；tenant_id 空视为删除该映射。"""
        dev = str(device_id or "").strip()
        tid = str(tenant_id or "").strip()
        if not dev:
            return
        conn = self._connect()
        try:
            if tid:
                conn.execute(
                    "INSERT INTO device_tenant_map(device_id, tenant_id, updated_at) "
                    "VALUES(?, ?, ?) ON CONFLICT(device_id) DO UPDATE SET "
                    "tenant_id=excluded.tenant_id, updated_at=excluded.updated_at",
                    (dev, tid, int(time.time())),
                )
            else:
                conn.execute("DELETE FROM device_tenant_map WHERE device_id=?", (dev,))
            conn.commit()
        except sqlite3.Error as e:
            logger.error(f"写入 device_tenant_map 失败: {e}")
            return
        with self._cache_lock:
            if tid:
                self._cache[dev] = tid
            else:
                self._cache.pop(dev, None)

    def all(self) -> dict:
        with self._cache_lock:
            return dict(self._cache)
