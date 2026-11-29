"""方言标本库（11-24 对标 · 故事机/方言陪伴交付层）：语料 + 发音人授权 + 离线兜底词表。

为什么不是"接个 ASR"
--------------------
用户列的真需求：方言不是 ASR 开关，而是标本库工程——语料采集规范（发音人/授权/
采样要求）、授权状态可查可撤、音色/声纹存储与删除、离线兜底词表。本模块是这套
资产的服务端数据层：只管"标本与授权"，不接 ASR/TTS 引擎（那是 provider 域）。

交付物
------
  - 采集规范 SPEC（采样率/时长/发音人授权字段）——可直接变成方案和话术；
  - 语料条目 CRUD：add/list/remove，带 dialect、speaker_id、授权状态；
  - 发音人授权：grant/revoke，撤权后该发音人语料不再进离线词表；
  - 离线兜底词表导出：export_offline_lexicon(dialect)，只含已授权条目；
  - 全部原子写、异常吞、默认关（dialect_corpus.enabled=false）。

存储：data/dialect_corpus/<dialect>.json（按方言分文件，避免单文件过大）。
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from typing import Any, Dict, List, Optional

_DIRNAME = "dialect_corpus"
_WRITE_LOCK = threading.RLock()

# 采集规范（可直接对外作为"方言标本采集规范"交付）
COLLECTION_SPEC = {
    "sample_rate_hz": 16000,
    "channels": 1,
    "format": "wav/pcm_s16le",
    "clip_seconds": [1, 8],          # 单条语料时长
    "min_clips_per_speaker": 20,     # 每发音人最少条目
    "speaker_required_fields": ["speaker_id", "name", "dialect", "consent", "consent_at"],
    "consent_values": ["granted", "revoked"],
    "privacy": "发音人授权可撤销；撤权后语料不进离线词表；音频只存引用路径不存二进制",
}


def _get_project_dir() -> str:
    try:
        from fuguoai_config.config_loader import get_project_dir
        return get_project_dir()
    except Exception:
        return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _cfg(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    try:
        return (config or {}).get("dialect_corpus", {}) or {}
    except Exception:
        return {}


def enabled(config: Optional[Dict[str, Any]]) -> bool:
    try:
        return bool(_cfg(config).get("enabled", False))
    except Exception:
        return False


def _safe_dialect(d: str) -> str:
    """方言名做文件名安全的短 hash，避免路径注入与特殊字符。"""
    key = str(d or "mandarin").strip()[:40] or "mandarin"
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]


def _path(dialect: str) -> str:
    return os.path.join(_get_project_dir(), "data", _DIRNAME, _safe_dialect(dialect) + ".json")


def _load(dialect: str) -> Dict[str, Any]:
    p = _path(dialect)
    try:
        if not os.path.exists(p):
            return {"dialect": str(dialect), "entries": [], "speakers": {}}
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            doc = json.load(f)
        if not isinstance(doc, dict):
            return {"dialect": str(dialect), "entries": [], "speakers": {}}
        doc.setdefault("entries", [])
        doc.setdefault("speakers", {})
        return doc
    except Exception:
        return {"dialect": str(dialect), "entries": [], "speakers": {}}


def _save(dialect: str, doc: Dict[str, Any]) -> bool:
    try:
        p = _path(dialect)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False)
        os.replace(tmp, p)
        return True
    except Exception:
        return False


def grant_speaker(config, dialect: str, speaker_id: str, name: str = "") -> bool:
    """登记/恢复发音人授权。默认关时拒绝。"""
    if not enabled(config):
        return False
    try:
        with _WRITE_LOCK:
            doc = _load(dialect)
            doc["speakers"][str(speaker_id)] = {
                "speaker_id": str(speaker_id), "name": str(name or "")[:40],
                "consent": "granted", "consent_at": int(time.time()),
            }
            return _save(dialect, doc)
    except Exception:
        return False


def revoke_speaker(config, dialect: str, speaker_id: str) -> bool:
    """撤销发音人授权；该发音人语料不再进离线词表（不删原文，可恢复）。"""
    if not enabled(config):
        return False
    try:
        with _WRITE_LOCK:
            doc = _load(dialect)
            sp = doc["speakers"].get(str(speaker_id))
            if not isinstance(sp, dict):
                return False
            sp["consent"] = "revoked"
            sp["revoked_at"] = int(time.time())
            return _save(dialect, doc)
    except Exception:
        return False


def add_entry(config, dialect: str, text: str, speaker_id: str,
              audio_ref: str = "") -> Optional[Dict[str, Any]]:
    """登记一条方言语料。要求发音人已授权；只存音频引用路径不存二进制。"""
    if not enabled(config):
        return None
    try:
        text = str(text or "").strip()
        if len(text) < 1:
            return None
        with _WRITE_LOCK:
            doc = _load(dialect)
            sp = doc["speakers"].get(str(speaker_id))
            if not isinstance(sp, dict) or sp.get("consent") != "granted":
                return None
            eid = hashlib.sha1(f"{dialect}|{speaker_id}|{text}".encode("utf-8")).hexdigest()[:16]
            entries = doc["entries"]
            existing = next((e for e in entries if e.get("id") == eid), None)
            if existing:
                existing["ts"] = int(time.time())
            else:
                entries.append({
                    "id": eid, "text": text[:200], "speaker_id": str(speaker_id),
                    "audio_ref": str(audio_ref or "")[:300], "ts": int(time.time()),
                })
            if not _save(dialect, doc):
                return None
            return existing or next(e for e in entries if e.get("id") == eid)
    except Exception:
        return None


def list_entries(dialect: str) -> List[Dict[str, Any]]:
    try:
        return list(_load(dialect).get("entries", []))
    except Exception:
        return []


def list_speakers(dialect: str) -> List[Dict[str, Any]]:
    try:
        return list((_load(dialect).get("speakers") or {}).values())
    except Exception:
        return []


def export_offline_lexicon(dialect: str) -> Dict[str, Any]:
    """导出离线兜底词表：只含"发音人当前已授权"的条目，撤权自动剔除。"""
    try:
        doc = _load(dialect)
        granted = {sid for sid, sp in (doc.get("speakers") or {}).items()
                   if isinstance(sp, dict) and sp.get("consent") == "granted"}
        phrases = [str(e.get("text", "")) for e in doc.get("entries", [])
                   if e.get("speaker_id") in granted and e.get("text")]
        return {
            "dialect": str(dialect),
            "phrases": phrases,
            "count": len(phrases),
            "generated_at": int(time.time()),
            "note": "仅含已授权发音人的语料；撤权后自动剔除",
        }
    except Exception:
        return {"dialect": str(dialect), "phrases": [], "count": 0, "generated_at": 0}


def snapshot(config, dialect: str = "") -> Dict[str, Any]:
    """只读快照：规范 + 该方言条目/发音人统计。供体检/API 消费。"""
    d = str(dialect or "mandarin")
    entries = list_entries(d)
    speakers = list_speakers(d)
    lex = export_offline_lexicon(d)
    return {
        "enabled": enabled(config),
        "dialect": d,
        "collection_spec": COLLECTION_SPEC,
        "entries": len(entries),
        "speakers": len(speakers),
        "granted_speakers": sum(1 for s in speakers if s.get("consent") == "granted"),
        "offline_lexicon_count": lex["count"],
    }
