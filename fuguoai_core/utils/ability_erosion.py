"""方向D：能力侵蚀监控 + 受保护记忆（零 token，默认关）。

行业实证（2026-11）：
  - 能力侵蚀：新技能挤掉旧通用技能（repository overwrite）；相似记忆检索冲突，
    「被找到」被误当成「真有用」。
  - 缓解：受保护条目 —— 反复被后续任务反馈支持的记忆升级为 protected，
    禁止自动改写/驱逐；合并而非删除；定期在固定探针上回归审计，退化告警。

本模块两件事（都不改 family_rag 的行为，只在其事实元数据上打标 + 只读审计）：
  1. protect_confirmed(config, device_id)：把「被确认多次」的 inferred 事实
     在独立 sidecar（data/ability_erosion/protected.json）标记为 protected，
     memory_consolidation.forget 读取该 sidecar，跳过 protected 条目。
  2. monitor(config, mechanism, pass_rate)：记录探针通过率趋势，
     连续下滑超过阈值 → erosion_alert。

默认关；关时全 no-op。异常全吞。
"""
from __future__ import annotations

import json
import os
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

_LOCK = threading.Lock()
_DIRNAME = "ability_erosion"
_PROTECTED = "protected.json"
_AUDIT = "audit.jsonl"


def _cfg(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    try:
        from fuguoai_core.utils import config_holder
        return (config if config is not None else config_holder.get_config()).get("ability_erosion") or {}
    except Exception:
        return (config or {}).get("ability_erosion") or {}


def enabled(config: Optional[Dict[str, Any]] = None) -> bool:
    try:
        return bool(_cfg(config).get("enabled", False))
    except Exception:
        return False


def _dir() -> str:
    try:
        from fuguoai_core.utils import self_evolution_sandbox as sb
        root = sb._get_project_dir()
    except Exception:
        root = os.getcwd() + os.sep
    return os.path.join(root, "data", _DIRNAME)


def _append(event: Dict[str, Any]) -> bool:
    try:
        row = dict(event)
        row.setdefault("ts", int(time.time()))
        p = os.path.join(_dir(), _AUDIT)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with _LOCK:
            with open(p, "a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        return True
    except Exception:
        return False


def _load_protected() -> Dict[str, Any]:
    try:
        p = os.path.join(_dir(), _PROTECTED)
        if os.path.exists(p):
            d = json.load(open(p, "r", encoding="utf-8"))
            return d if isinstance(d, dict) else {}
    except Exception:
        pass
    return {}


def _save_protected(doc: Dict[str, Any]) -> bool:
    try:
        p = os.path.join(_dir(), _PROTECTED)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with _LOCK:
            with open(p, "w", encoding="utf-8") as f:
                json.dump(doc, f, ensure_ascii=False, indent=2)
        return True
    except Exception:
        return False


def is_protected(fact_id: str) -> bool:
    """供 memory_consolidation.forget 读取：事实是否受保护（禁自动驱逐）。"""
    try:
        rec = _load_protected().get(str(fact_id))
        return bool(rec and rec.get("protected"))
    except Exception:
        return False


def protect_confirmed(config: Optional[Dict[str, Any]], device_id: str,
                      fact_id: str, confirm_source: str = "") -> bool:
    """把一条 inferred 事实标记受保护。由 verdict/confirm 信号触发，不自动扫描。"""
    if not enabled(config):
        return False
    try:
        doc = _load_protected()
        rec = doc.get(str(fact_id)) or {"fact_id": str(fact_id), "device_id": str(device_id),
                                        "confirms": 0, "ts": int(time.time())}
        rec["confirms"] = int(rec.get("confirms", 0)) + 1
        rec["last_source"] = str(confirm_source)[:80]
        need = int(_cfg(config).get("protect_after", 3))
        rec["protected"] = rec["confirms"] >= need
        doc[str(fact_id)] = rec
        ok = _save_protected(doc)
        if ok and rec["protected"]:
            _append({"action": "protected", "fact_id": str(fact_id),
                     "device_id": str(device_id), "confirms": rec["confirms"]})
        return ok
    except Exception:
        return False


def monitor(config: Optional[Dict[str, Any]], mechanism: str,
            pass_rate: float, device_id: str = "") -> Optional[Dict[str, Any]]:
    """记录探针通过率趋势；连续下滑超阈值 → erosion_alert。返回告警（若有）。"""
    if not enabled(config):
        return None
    try:
        _append({"action": "probe_rate", "mechanism": str(mechanism),
                 "pass_rate": round(float(pass_rate), 4),
                 "device_id": str(device_id or "")[:80]})
        # 读该机制最近 N 次趋势
        p = os.path.join(_dir(), _AUDIT)
        rates: List[float] = []
        if os.path.exists(p):
            for line in open(p, "r", encoding="utf-8", errors="replace"):
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                    if ev.get("action") == "probe_rate" and ev.get("mechanism") == mechanism:
                        rates.append(float(ev.get("pass_rate", 0)))
                except Exception:
                    pass
        window = int(_cfg(config).get("trend_window", 5))
        recent = rates[-window:]
        if len(recent) < window:
            return None
        drop = float(_cfg(config).get("erosion_drop", 0.2))
        # 单调不增 且 首末差超阈值
        if all(recent[i] >= recent[i + 1] for i in range(len(recent) - 1)) and \
                (recent[0] - recent[-1]) >= drop:
            alert = {"action": "erosion_alert", "mechanism": str(mechanism),
                     "from": recent[0], "to": recent[-1], "window": window}
            _append(alert)
            return alert
        return None
    except Exception:
        return None


def alerts(limit: int = 50) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    try:
        p = os.path.join(_dir(), _AUDIT)
        if os.path.exists(p):
            for line in open(p, "r", encoding="utf-8", errors="replace"):
                if line.strip():
                    try:
                        ev = json.loads(line)
                        if ev.get("action") == "erosion_alert":
                            out.append(ev)
                    except Exception:
                        pass
        return list(reversed(out))[:limit]
    except Exception:
        return out


def snapshot(config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    doc = _load_protected()
    return {
        "enabled": enabled(config),
        "protected_facts": sum(1 for v in doc.values() if v.get("protected")),
        "candidates": len(doc),
        "erosion_alerts": len(alerts()),
    }
