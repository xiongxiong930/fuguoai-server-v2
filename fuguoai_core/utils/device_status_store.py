"""设备实时状态（电量等）存储：固件上报 → 落库 → 小程序设备列表透出。

背景（2026-12-11 合同附件一盘点）：
附件一要求「可查看设备状态与电量」，但回源确认——固件当前**不上报电量**
（全仓仅 intent_llm 提示词样例提到 get_battery_level，无实际数据链路），
后端 devices 列表也无 battery 字段，前端只能显示「设备未上报」。

本存储补齐后端这一环，且**绝不伪造数据**：
- 固件经 IoT states 上报 battery/电量属性时，写入本表；
- 小程序设备列表读本表原样透出；未上报则返回 None + battery_reported=False；
- 契约先行：固件接入后无需改后端即可显示。

表落 data/device_agent.db（与 device_binding / device_tenant_map 同库）。
进程内缓存 + 写穿，热路径零 SQLite；重启从库全量加载。

公开 API：
  get_device_status_store().get(device_id) -> dict  # {"battery": int|None, "battery_reported": bool, "updated_at": int}
  get_device_status_store().set_battery(device_id, value) -> None
"""
import logging
import os
import sqlite3
import threading
import time

from fuguoai_config.config_loader import get_project_dir

TAG = "device_status_store"
logger = logging.getLogger(TAG)

_thread_local = threading.local()
_INSTANCE = None
_INIT_LOCK = threading.Lock()


def get_device_status_store() -> "DeviceStatusStore":
    global _INSTANCE
    if _INSTANCE is None:
        with _INIT_LOCK:
            if _INSTANCE is None:
                _INSTANCE = DeviceStatusStore()
    return _INSTANCE


class DeviceStatusStore:
    """设备实时状态持久化；内存缓存热路径零 SQLite。"""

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
                "CREATE TABLE IF NOT EXISTS device_status ("
                "device_id TEXT PRIMARY KEY, battery INTEGER, updated_at INTEGER)"
            )
            conn.commit()
        except sqlite3.Error as e:
            logger.error(f"建表 device_status 失败: {e}")

    def _load(self, conn: sqlite3.Connection) -> None:
        try:
            rows = conn.execute(
                "SELECT device_id, battery, updated_at FROM device_status"
            ).fetchall()
            with self._cache_lock:
                self._cache = {
                    str(r[0]): {"battery": r[1], "updated_at": r[2]}
                    for r in rows if r[0]
                }
            logger.info(f"device_status 加载 {len(self._cache)} 条")
        except sqlite3.Error as e:
            logger.warning(f"加载 device_status 失败: {e}")

    def get(self, device_id: str) -> dict:
        """返回设备状态；未上报电量时 battery=None, battery_reported=False。"""
        dev = str(device_id or "").strip()
        base = {"battery": None, "battery_reported": False, "updated_at": None}
        if not dev:
            return base
        with self._cache_lock:
            rec = self._cache.get(dev)
        if not rec:
            return base
        return {
            "battery": rec.get("battery"),
            "battery_reported": rec.get("battery") is not None,
            "updated_at": rec.get("updated_at"),
        }

    def set_battery(self, device_id: str, value) -> None:
        """写入电量百分比（0-100）；非法值忽略。None 视为清除上报。"""
        dev = str(device_id or "").strip()
        if not dev:
            return
        if value is None:
            battery = None
        else:
            try:
                battery = int(value)
            except (TypeError, ValueError):
                logger.warning(f"忽略非法电量上报 device={dev} value={value!r}")
                return
            if not (0 <= battery <= 100):
                logger.warning(f"忽略越界电量上报 device={dev} value={battery}")
                return
        conn = self._connect()
        ts = int(time.time())
        try:
            conn.execute(
                "INSERT INTO device_status(device_id, battery, updated_at) "
                "VALUES(?, ?, ?) ON CONFLICT(device_id) DO UPDATE SET "
                "battery=excluded.battery, updated_at=excluded.updated_at",
                (dev, battery, ts),
            )
            conn.commit()
        except sqlite3.Error as e:
            logger.error(f"写入 device_status 失败: {e}")
            return
        with self._cache_lock:
            self._cache[dev] = {"battery": battery, "updated_at": ts}
