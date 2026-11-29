"""动作非遗纠错（11-24 对标 · 文创非遗交付层）：骨骼关键点模板库 + 实时比对 + 阈值。

对标：曲阜《数小承》把八佾舞的转身/抬手/踏步录成动作数据库，AI 动作识别实时比对
纠错，学生对着屏幕练礼乐——非遗教"动作"而不是"讲故事"。

本模块做什么（纯后端判定，端侧/视觉给关键点，后端做库+比对）
--------------------------------------------------------------
  - 动作模板库：注册一个动作的标准骨骼关键点（归一化坐标 + 容差）；
  - 实时比对：输入学生关键点 → 逐点欧氏距离 → 超容差的点判为偏差；
  - 可配置阈值：per-joint 容差 + 整体通过率阈值（pass_ratio）；
  - 输出：是否通过 + 逐关节偏差明细（可直接驱动前端"哪个手抬错了"提示）；
  - 默认关、零 token、异常吞。存储 data/motion_templates/<action_id>.json。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

_DIRNAME = "motion_templates"
_WRITE_LOCK = threading.RLock()


def _get_project_dir() -> str:
    try:
        from fuguoai_config.config_loader import get_project_dir
        return get_project_dir()
    except Exception:
        return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _cfg(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    try:
        return (config or {}).get("motion_correction", {}) or {}
    except Exception:
        return {}


def enabled(config: Optional[Dict[str, Any]]) -> bool:
    try:
        return bool(_cfg(config).get("enabled", False))
    except Exception:
        return False


def _path(action_id: str) -> str:
    safe = hashlib.sha1(str(action_id or "").encode("utf-8")).hexdigest()[:16]
    return os.path.join(_get_project_dir(), "data", _DIRNAME, safe + ".json")


def _load(action_id: str) -> Dict[str, Any]:
    try:
        p = _path(action_id)
        if not os.path.exists(p):
            return {}
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            doc = json.load(f)
        return doc if isinstance(doc, dict) else {}
    except Exception:
        return {}


def _save(action_id: str, doc: Dict[str, Any]) -> bool:
    try:
        p = _path(action_id)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False)
        os.replace(tmp, p)
        return True
    except Exception:
        return False


def _normalize(points: Sequence) -> Optional[List[Tuple[float, float]]]:
    """关键点归一化为 [(x,y)]：接受 dict{x,y} 或 [x,y]，过滤非法值。"""
    try:
        out = []
        for p in points:
            if isinstance(p, dict):
                x, y = float(p.get("x", 0)), float(p.get("y", 0))
            elif isinstance(p, (list, tuple)) and len(p) >= 2:
                x, y = float(p[0]), float(p[1])
            else:
                continue
            if math.isfinite(x) and math.isfinite(y):
                out.append((x, y))
        return out or None
    except Exception:
        return None


def register_template(config, action_id: str, name: str,
                      keypoints: Sequence, tolerance: float = 0.08,
                      joint_names: Optional[List[str]] = None) -> Optional[Dict[str, Any]]:
    """注册/更新动作模板。keypoints 为归一化坐标（建议 0-1）。"""
    if not enabled(config):
        return None
    try:
        pts = _normalize(keypoints)
        if not pts:
            return None
        with _WRITE_LOCK:
            doc = {
                "action_id": str(action_id), "name": str(name or "")[:60],
                "keypoints": pts,
                "tolerance": min(1.0, max(0.0, float(tolerance))),
                "joint_names": [str(x) for x in (joint_names or [])],
                "ts": int(time.time()),
            }
            return doc if _save(action_id, doc) else None
    except Exception:
        return None


def compare(config, action_id: str, observed: Sequence,
            tolerance: float = 0.0) -> Dict[str, Any]:
    """实时比对：返回 passed + 逐关节偏差。tolerance=0 时用模板自带容差。"""
    out = {"passed": False, "action_id": str(action_id), "errors": [],
           "joint_count": 0, "pass_ratio": 0.0, "reason": ""}
    if not enabled(config):
        out["reason"] = "disabled"
        return out
    try:
        tpl = _load(action_id)
        if not tpl:
            out["reason"] = "template_missing"
            return out
        ref = tpl.get("keypoints") or []
        obs = _normalize(observed)
        if not obs:
            out["reason"] = "invalid_keypoints"
            return out
        tol = float(tolerance) if tolerance > 0 else float(tpl.get("tolerance", 0.08))
        names = tpl.get("joint_names") or []
        n = min(len(ref), len(obs))
        if n == 0:
            out["reason"] = "empty_template"
            return out
        cfg = _cfg(config)
        pass_ratio_floor = min(1.0, max(0.0, float(cfg.get("pass_ratio", 0.8))))
        details = []
        ok_count = 0
        for i in range(n):
            d = math.sqrt((ref[i][0] - obs[i][0]) ** 2 + (ref[i][1] - obs[i][1]) ** 2)
            ok = d <= tol
            ok_count += 1 if ok else 0
            details.append({
                "joint": names[i] if i < len(names) else f"j{i}",
                "deviation": round(d, 4), "ok": ok,
            })
        ratio = ok_count / n
        out.update(
            passed=ratio >= pass_ratio_floor,
            joint_count=n,
            pass_ratio=round(ratio, 4),
            tolerance=tol,
            errors=[d for d in details if not d["ok"]],
            reason="ok" if ratio >= pass_ratio_floor else "below_threshold",
        )
        return out
    except Exception:
        out["reason"] = "error"
        return out


def snapshot(config, action_id: str = "") -> Dict[str, Any]:
    tpl = _load(action_id) if action_id else {}
    return {
        "enabled": enabled(config),
        "action_id": str(action_id),
        "has_template": bool(tpl),
        "joint_count": len(tpl.get("keypoints", [])) if tpl else 0,
        "tolerance": tpl.get("tolerance") if tpl else None,
    }
