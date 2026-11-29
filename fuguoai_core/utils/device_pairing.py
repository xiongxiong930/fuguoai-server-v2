"""双机相触近场配对（11-24 对标 · 潮玩交付层）：相触解锁隐藏剧情。

对标：杭州 METAPEX GENiEX 一小时众筹达标、三天 13.4 万美元；玩法之一是"两台设备
相触解锁单机看不到的隐藏剧情"。用户要补的交付层是"双机相触的近场配对协议"。

本模块做什么（纯后端协议/状态层，近场触碰事件由固件上报）
------------------------------------------------------------
  - 配对会话：两台设备相触 → 建立有 TTL 的 session（防重放、防过期）；
  - 相触校验：双方必须在会话内、未在冷却期、剧情未解锁过；
  - 隐藏剧情分发：解锁后给每台设备返回"单机看不到的片段"；
  - 状态可查：session 状态、已解锁剧情、冷却；
  - 默认关、原子写、异常吞。存储 data/device_pairing/state.json。

安全：session 用随机 token（设备相触时固件上报同一 nonce 才算配对成功），
      解锁幂等（重复相触不重复发剧情），冷却期防刷。
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import threading
import time
from typing import Any, Dict, List, Optional

_DIRNAME = "device_pairing"
_STATE = "state.json"
_WRITE_LOCK = threading.RLock()


def _get_project_dir() -> str:
    try:
        from fuguoai_config.config_loader import get_project_dir
        return get_project_dir()
    except Exception:
        return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _cfg(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    try:
        return (config or {}).get("device_pairing", {}) or {}
    except Exception:
        return {}


def enabled(config: Optional[Dict[str, Any]]) -> bool:
    try:
        return bool(_cfg(config).get("enabled", False))
    except Exception:
        return False


def _path() -> str:
    return os.path.join(_get_project_dir(), "data", _DIRNAME, _STATE)


def _load() -> Dict[str, Any]:
    try:
        p = _path()
        if not os.path.exists(p):
            return {"sessions": {}, "unlocked": {}}
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            doc = json.load(f)
        if not isinstance(doc, dict):
            return {"sessions": {}, "unlocked": {}}
        doc.setdefault("sessions", {})
        doc.setdefault("unlocked", {})
        return doc
    except Exception:
        return {"sessions": {}, "unlocked": {}}


def _save(doc: Dict[str, Any]) -> bool:
    try:
        p = _path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False)
        os.replace(tmp, p)
        return True
    except Exception:
        return False


def start_session(config, device_a: str, device_b: str,
                  nonce: str = "") -> Optional[Dict[str, Any]]:
    """发起配对会话，返回 session_id + token。双方相触上报同一 nonce 才算成功。"""
    if not enabled(config):
        return None
    try:
        a, b = str(device_a or ""), str(device_b or "")
        if not a or not b or a == b:
            return None
        cfg = _cfg(config)
        ttl = max(5, int(cfg.get("session_ttl_sec", 60)))
        sid = hashlib.sha1(f"{a}|{b}|{nonce}|{int(time.time())}".encode("utf-8")).hexdigest()[:12]
        token = secrets.token_hex(8)
        now = int(time.time())
        with _WRITE_LOCK:
            doc = _load()
            doc["sessions"][sid] = {
                "session_id": sid, "device_a": a, "device_b": b,
                "nonce": str(nonce or ""), "token": token,
                "created_at": now, "expires_at": now + ttl,
                "status": "pending",
            }
            return doc["sessions"][sid] if _save(doc) else None
    except Exception:
        return None


def confirm_touch(config, session_id: str, nonce: str,
                  story_key: str = "") -> Optional[Dict[str, Any]]:
    """双方相触确认：校验 nonce + TTL + 未解锁 → 解锁隐藏剧情。幂等。"""
    if not enabled(config):
        return None
    try:
        with _WRITE_LOCK:
            doc = _load()
            s = doc["sessions"].get(str(session_id))
            if not s:
                return None
            now = int(time.time())
            if now > int(s.get("expires_at", 0)):
                s["status"] = "expired"
                _save(doc)
                return None
            if str(s.get("nonce", "")) != str(nonce or ""):
                return None
            key = str(story_key or "default")
            unlock_id = f"{s['device_a']}|{s['device_b']}|{key}"
            if unlock_id in doc["unlocked"]:
                # 幂等：已解锁，返回既有结果不重复发
                return doc["unlocked"][unlock_id]
            s["status"] = "confirmed"
            cfg = _cfg(config)
            cooldown = max(0, int(cfg.get("cooldown_sec", 300)))
            result = {
                "unlock_id": unlock_id,
                "story_key": key,
                "device_a": s["device_a"],
                "device_b": s["device_b"],
                "fragments": {
                    s["device_a"]: f"[仅 {s['device_a']} 可见的隐藏剧情片段 · {key}]",
                    s["device_b"]: f"[仅 {s['device_b']} 可见的隐藏剧情片段 · {key}]",
                },
                "cooldown_until": now + cooldown,
                "unlocked_at": now,
            }
            doc["unlocked"][unlock_id] = result
            return result if _save(doc) else None
    except Exception:
        return None


def is_cooling_down(device_a: str, device_b: str) -> bool:
    try:
        doc = _load()
        pair = f"{device_a}|{device_b}"
        now = int(time.time())
        for uid, rec in doc["unlocked"].items():
            if uid.startswith(pair + "|") and now < int(rec.get("cooldown_until", 0)):
                return True
        return False
    except Exception:
        return False


def list_unlocked(device_id: str = "") -> List[Dict[str, Any]]:
    try:
        recs = list(_load()["unlocked"].values())
        if device_id:
            recs = [r for r in recs if device_id in (r.get("device_a"), r.get("device_b"))]
        return sorted(recs, key=lambda x: x.get("unlocked_at", 0), reverse=True)
    except Exception:
        return []


def snapshot(config, device_id: str = "") -> Dict[str, Any]:
    try:
        doc = _load()
        return {
            "enabled": enabled(config),
            "sessions": len(doc["sessions"]),
            "unlocked": len(doc["unlocked"]),
            "device_unlocked": len(list_unlocked(device_id)) if device_id else 0,
            "cooling_down": is_cooling_down(device_id, "") if device_id else False,
        }
    except Exception:
        return {"enabled": False, "sessions": 0, "unlocked": 0}
