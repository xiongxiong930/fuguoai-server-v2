"""家庭/成员/设备授权存储（多用户隔离 v1）。

目标：在既有 device_binding.user_id（设备 owner）不变的前提下，增加家庭共享层：
- owner：设备绑定者，或家庭创建者；拥有全部权限
- member：可查看、使用、修改设备配置；不能解绑/删除/迁移/授权
- viewer：只读

默认行为：没有任何 family 数据时，所有权限判断都回落到原 device_binding.user_id，
老用户/老设备零行为变化。

表落 data/device_agent.db，与 device_binding 同库。
"""
import logging
import os
import secrets
import sqlite3
import threading
import time

from fuguoai_config.config_loader import get_project_dir

from fuguoai_core.utils.util import normalize_device_id

TAG = "family_access_store"
logger = logging.getLogger(TAG)

_ROLES = ("owner", "member", "viewer")
_ROLE_RANK = {"viewer": 1, "member": 2, "owner": 3}
_PERMISSION_RANK = {"read": 1, "use": 2, "write": 2, "admin": 3}

_INSTANCE = None
_INIT_LOCK = threading.Lock()


def get_family_access_store() -> "FamilyAccessStore":
    global _INSTANCE
    if _INSTANCE is None:
        with _INIT_LOCK:
            if _INSTANCE is None:
                _INSTANCE = FamilyAccessStore()
    return _INSTANCE


def _clean_user(value) -> str:
    return str(value or "").strip()


class FamilyAccessStore:
    def __init__(self, db_path: str = None):
        self.db_path = db_path or (get_project_dir() + "data/device_agent.db")
        d = os.path.dirname(self.db_path)
        if d:
            os.makedirs(d, exist_ok=True)
        self._ensure()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=5)
        conn.row_factory = sqlite3.Row
        return conn

    def _ensure(self) -> None:
        try:
            with self._connect() as conn:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS families ("
                    "family_id TEXT PRIMARY KEY, owner_user_id TEXT NOT NULL, "
                    "name TEXT, created_at INTEGER, updated_at INTEGER)"
                )
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS family_members ("
                    "family_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL, "
                    "invited_by TEXT, created_at INTEGER, "
                    "PRIMARY KEY(family_id, user_id))"
                )
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS family_devices ("
                    "device_id TEXT PRIMARY KEY, family_id TEXT NOT NULL, "
                    "granted_by TEXT, created_at INTEGER)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_family_members_user "
                    "ON family_members(user_id)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_family_devices_family "
                    "ON family_devices(family_id)"
                )
                conn.commit()
        except sqlite3.Error as e:
            logger.error(f"初始化 family 表失败: {e}")

    # ---- family ----
    def create_family(self, owner_user_id: str, name: str = "") -> dict:
        owner = _clean_user(owner_user_id)
        if not owner:
            raise ValueError("owner_user_id 不能为空")
        fid = "fam_" + secrets.token_hex(6)
        now = int(time.time())
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO families(family_id, owner_user_id, name, created_at, updated_at) "
                "VALUES(?, ?, ?, ?, ?)",
                (fid, owner, str(name or "").strip(), now, now),
            )
            conn.execute(
                "INSERT INTO family_members(family_id, user_id, role, invited_by, created_at) "
                "VALUES(?, ?, 'owner', ?, ?)",
                (fid, owner, owner, now),
            )
            conn.commit()
        return self.get_family(fid) or {"family_id": fid, "owner_user_id": owner, "name": name}

    def get_family(self, family_id: str) -> dict:
        fid = _clean_user(family_id)
        if not fid:
            return {}
        with self._connect() as conn:
            r = conn.execute("SELECT * FROM families WHERE family_id=?", (fid,)).fetchone()
        return dict(r) if r else {}

    def list_families_for_user(self, user_id: str) -> list:
        uid = _clean_user(user_id)
        if not uid:
            return []
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT f.family_id, f.owner_user_id, f.name, f.created_at, f.updated_at, "
                "m.role FROM families f JOIN family_members m ON f.family_id=m.family_id "
                "WHERE m.user_id=? ORDER BY f.created_at DESC",
                (uid,),
            ).fetchall()
        return [dict(r) for r in rows]

    # ---- members ----
    def list_members(self, family_id: str) -> list:
        fid = _clean_user(family_id)
        if not fid:
            return []
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT user_id, role, invited_by, created_at FROM family_members "
                "WHERE family_id=? ORDER BY CASE role WHEN 'owner' THEN 0 WHEN 'member' THEN 1 ELSE 2 END, created_at",
                (fid,),
            ).fetchall()
        return [dict(r) for r in rows]

    def is_owner(self, family_id: str, user_id: str) -> bool:
        fid, uid = _clean_user(family_id), _clean_user(user_id)
        if not fid or not uid:
            return False
        with self._connect() as conn:
            r = conn.execute(
                "SELECT role FROM family_members WHERE family_id=? AND user_id=?",
                (fid, uid),
            ).fetchone()
        return bool(r and r["role"] == "owner")

    def role_in_family(self, family_id: str, user_id: str) -> str:
        fid, uid = _clean_user(family_id), _clean_user(user_id)
        if not fid or not uid:
            return ""
        with self._connect() as conn:
            r = conn.execute(
                "SELECT role FROM family_members WHERE family_id=? AND user_id=?",
                (fid, uid),
            ).fetchone()
        return str(r["role"]) if r else ""

    def add_member(self, family_id: str, user_id: str, role: str, actor_user_id: str = "") -> dict:
        fid, uid = _clean_user(family_id), _clean_user(user_id)
        role = _clean_user(role)
        if not fid or not uid:
            raise ValueError("family_id 与 user_id 不能为空")
        if role not in ("member", "viewer"):
            raise ValueError("role 只能是 member 或 viewer")
        if not self.is_owner(fid, actor_user_id):
            raise PermissionError("只有家庭 owner 可添加成员")
        now = int(time.time())
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO family_members(family_id, user_id, role, invited_by, created_at) "
                "VALUES(?, ?, ?, ?, ?) ON CONFLICT(family_id, user_id) DO UPDATE SET "
                "role=excluded.role, invited_by=excluded.invited_by",
                (fid, uid, role, _clean_user(actor_user_id) or None, now),
            )
            conn.commit()
        return {"family_id": fid, "user_id": uid, "role": role}

    def remove_member(self, family_id: str, user_id: str, actor_user_id: str = "") -> bool:
        fid, uid = _clean_user(family_id), _clean_user(user_id)
        if not fid or not uid:
            return False
        if not self.is_owner(fid, actor_user_id):
            raise PermissionError("只有家庭 owner 可移除成员")
        if self.role_in_family(fid, uid) == "owner":
            raise ValueError("不能移除家庭 owner")
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM family_members WHERE family_id=? AND user_id=?", (fid, uid)
            )
            conn.commit()
        return cur.rowcount > 0

    # ---- devices ----
    def list_devices(self, family_id: str) -> list:
        fid = _clean_user(family_id)
        if not fid:
            return []
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT device_id, family_id, granted_by, created_at FROM family_devices "
                "WHERE family_id=? ORDER BY created_at DESC",
                (fid,),
            ).fetchall()
        return [dict(r) for r in rows]

    def device_family(self, device_id: str) -> str:
        did = normalize_device_id(device_id)
        if not did:
            return ""
        with self._connect() as conn:
            r = conn.execute(
                "SELECT family_id FROM family_devices WHERE device_id=?", (did,)
            ).fetchone()
        return str(r["family_id"]) if r else ""

    def grant_device(self, device_id: str, family_id: str, actor_user_id: str = "") -> dict:
        did, fid = normalize_device_id(device_id), _clean_user(family_id)
        if not did or not fid:
            raise ValueError("device_id 与 family_id 不能为空")
        if not self.is_owner(fid, actor_user_id):
            raise PermissionError("只有家庭 owner 可授权设备")
        now = int(time.time())
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO family_devices(device_id, family_id, granted_by, created_at) "
                "VALUES(?, ?, ?, ?) ON CONFLICT(device_id) DO UPDATE SET "
                "family_id=excluded.family_id, granted_by=excluded.granted_by, "
                "created_at=excluded.created_at",
                (did, fid, _clean_user(actor_user_id) or None, now),
            )
            conn.commit()
        return {"device_id": did, "family_id": fid}

    def revoke_device(self, device_id: str, family_id: str = "", actor_user_id: str = "") -> bool:
        did, fid = normalize_device_id(device_id), _clean_user(family_id)
        if not did:
            return False
        if fid and not self.is_owner(fid, actor_user_id):
            raise PermissionError("只有家庭 owner 可取消设备授权")
        with self._connect() as conn:
            if fid:
                cur = conn.execute(
                    "DELETE FROM family_devices WHERE device_id=? AND family_id=?", (did, fid)
                )
            else:
                cur = conn.execute("DELETE FROM family_devices WHERE device_id=?", (did,))
            conn.commit()
        return cur.rowcount > 0

    # ---- permission helpers ----
    def role_for_device_owner(self, device_owner_id: str, device_id: str, user_id: str) -> str:
        """返回 user 对设备的角色；无授权返回空串。"""
        uid = _clean_user(user_id)
        owner = _clean_user(device_owner_id)
        if not uid:
            return ""
        if owner and owner == uid:
            return "owner"
        fid = self.device_family(device_id)
        if not fid:
            return ""
        role = self.role_in_family(fid, uid)
        return role if role in _ROLES else ""

    def can_access_device_owner(self, device_owner_id: str, device_id: str,
                                user_id: str, permission: str = "read") -> bool:
        role = self.role_for_device_owner(device_owner_id, device_id, user_id)
        if not role:
            return False
        need = _PERMISSION_RANK.get(permission, _PERMISSION_RANK["read"])
        return _ROLE_RANK.get(role, 0) >= need

    def can_access(self, binding, user_id: str, raw_device_id: str,
                   permission: str = "read") -> bool:
        did = normalize_device_id(raw_device_id)
        if not did:
            return False
        owner = ""
        for d in binding.list_all():
            if normalize_device_id(d.get("device_id", "")) == did:
                owner = _clean_user(d.get("user_id"))
                break
        return self.can_access_device_owner(owner, did, user_id, permission)

    def accessible_device(self, binding, user_id: str, raw_device_id: str,
                          permission: str = "read"):
        """返回可访问的原始存储 device_id；无权限返回 None。"""
        did = normalize_device_id(raw_device_id)
        if not did:
            return None
        for d in binding.list_all():
            stored = d.get("device_id", "")
            if normalize_device_id(stored) != did:
                continue
            if self.can_access_device_owner(d.get("user_id"), did, user_id, permission):
                return stored
            return None
        return None

    def accessible_device_ids(self, binding, user_id: str, permission: str = "read") -> set:
        """返回当前用户可访问的原始存储 device_id 集合。"""
        result = set()
        for d in binding.list_all():
            stored = d.get("device_id", "")
            did = normalize_device_id(stored)
            if did and self.can_access_device_owner(d.get("user_id"), did, user_id, permission):
                result.add(stored)
        return result
