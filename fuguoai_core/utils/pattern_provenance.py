"""纹样确权链（11-24 对标 · 文创非遗交付层）：生成即登记、可追溯原纹样。

对标：楚雄彝绣 5 万绣娘库 + 1700 种纹样版权库 + AI 纹样生成，设计周期 15 天→3 天，
带动 6.2 万绣娘增收。用户要补的交付层是"纹样确权链"——生成即登记、可追溯原纹样。

本模块做什么（纯后端数据层，不调生成模型）
--------------------------------------------
  - 原纹样登记：内容哈希指纹（去空白/规范化）+ 传承人 + 来源 + 授权状态；
  - 生成物登记：关联 parent_id（原纹样）或 reference_ids（参考纹样）→ 可追溯；
  - 确权清单导出：某纹样的完整溯源链（原纹样 + 所有生成物 + 授权状态）；
  - 授权门：未授权原纹样不得作为商用生成物来源（可配置严格度）；
  - 默认关、原子写、异常吞。存储 data/pattern_provenance/registry.json。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from typing import Any, Dict, List, Optional

_DIRNAME = "pattern_provenance"
_REGISTRY = "registry.json"
_WRITE_LOCK = threading.RLock()
_WS = re.compile(r"\s+")


def _get_project_dir() -> str:
    try:
        from fuguoai_config.config_loader import get_project_dir
        return get_project_dir()
    except Exception:
        return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _cfg(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    try:
        return (config or {}).get("pattern_provenance", {}) or {}
    except Exception:
        return {}


def enabled(config: Optional[Dict[str, Any]]) -> bool:
    try:
        return bool(_cfg(config).get("enabled", False))
    except Exception:
        return False


def fingerprint(content: str) -> str:
    """纹样内容指纹：去空白 + 规范化后 sha1（同纹样不同排版收敛到同一 id）。"""
    norm = _WS.sub("", str(content or "")).strip()
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()[:16]


def _path() -> str:
    return os.path.join(_get_project_dir(), "data", _DIRNAME, _REGISTRY)


def _load() -> Dict[str, Any]:
    p = _path()
    try:
        if not os.path.exists(p):
            return {"patterns": {}}
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            doc = json.load(f)
        if not isinstance(doc, dict):
            return {"patterns": {}}
        doc.setdefault("patterns", {})
        return doc
    except Exception:
        return {"patterns": {}}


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


def register_original(config, content: str, inheritor: str,
                      origin: str = "", license: str = "owned") -> Optional[Dict[str, Any]]:
    """登记一条原纹样（版权库）。license: owned/licensed/public_domain。"""
    if not enabled(config):
        return None
    try:
        pid = fingerprint(content)
        with _WRITE_LOCK:
            doc = _load()
            existing = doc["patterns"].get(pid)
            if existing and existing.get("kind") == "original":
                return existing
            rec = {
                "id": pid, "kind": "original", "fingerprint": pid,
                "inheritor": str(inheritor or "")[:60],
                "origin": str(origin or "")[:120],
                "license": str(license or "owned"),
                "content": str(content or "")[:500],
                "ts": int(time.time()),
            }
            doc["patterns"][pid] = rec
            return rec if _save(doc) else None
    except Exception:
        return None


def register_generated(config, content: str, parent_id: str = "",
                       reference_ids: Optional[List[str]] = None,
                       strict_license: bool = True) -> Optional[Dict[str, Any]]:
    """登记一条 AI 生成物。strict_license=true 时，父纹样须已登记且非未授权。"""
    if not enabled(config):
        return None
    try:
        with _WRITE_LOCK:
            doc = _load()
            refs = [str(x) for x in (reference_ids or []) if x]
            if strict_license:
                linked = [x for x in ([parent_id] + refs) if x]
                for rid in linked:
                    src = doc["patterns"].get(rid)
                    if src is None or src.get("license") == "unlicensed":
                        return None
            gid = fingerprint(content) + "_g" + hashlib.sha1(
                f"{parent_id}|{','.join(refs)}|{int(time.time())}".encode("utf-8")
            ).hexdigest()[:4]
            rec = {
                "id": gid, "kind": "generated", "fingerprint": fingerprint(content),
                "parent_id": str(parent_id or ""), "reference_ids": refs,
                "content": str(content or "")[:500], "ts": int(time.time()),
            }
            doc["patterns"][gid] = rec
            return rec if _save(doc) else None
    except Exception:
        return None


def trace_lineage(pattern_id: str) -> List[Dict[str, Any]]:
    """追溯一个纹样的完整血缘：自身 + 父 + 引用 + 所有子生成物。"""
    try:
        doc = _load()
        patterns = doc["patterns"]
        root = patterns.get(pattern_id)
        if not root:
            return []
        chain = [dict(root, role="self")]
        for rid in ([root.get("parent_id", "")] + list(root.get("reference_ids") or [])):
            if rid and rid in patterns:
                chain.append(dict(patterns[rid], role="source"))
        for pid, rec in patterns.items():
            if rec.get("parent_id") == pattern_id or pattern_id in (rec.get("reference_ids") or []):
                chain.append(dict(rec, role="derived"))
        return chain
    except Exception:
        return []


def export_certificate(pattern_id: str) -> Dict[str, Any]:
    """导出确权清单（可对外作为确权证明的数据附件）。"""
    chain = trace_lineage(pattern_id)
    return {
        "pattern_id": pattern_id,
        "chain": chain,
        "chain_length": len(chain),
        "generated_at": int(time.time()),
        "note": "生成即登记、可追溯原纹样；授权状态以 license 字段为准",
    }


def list_patterns(kind: str = "") -> List[Dict[str, Any]]:
    try:
        recs = list(_load()["patterns"].values())
        if kind:
            recs = [r for r in recs if r.get("kind") == kind]
        return sorted(recs, key=lambda x: x.get("ts", 0), reverse=True)
    except Exception:
        return []


def snapshot(config) -> Dict[str, Any]:
    try:
        recs = list_patterns()
        return {
            "enabled": enabled(config),
            "total": len(recs),
            "originals": sum(1 for r in recs if r.get("kind") == "original"),
            "generated": sum(1 for r in recs if r.get("kind") == "generated"),
        }
    except Exception:
        return {"enabled": False, "total": 0}
