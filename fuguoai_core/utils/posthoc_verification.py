"""方向B：事后效果回验（零 token，默认关）。

可信执行环（方向一）的 verify 只验「override 值对不对」(consistent)，
不验「改完之后效果有没有变好」。行业三层验证指出：结果验证缺位时，
反思只是猜测。本模块补上「结果验证 + 坏了自动退」：

  execute 后登记一条 pending 观察 → 观察 N 轮隐式反馈 →
  若 satisfaction 明显低于改前基线 → 自动生成 rollback 建议（不自动执行，
  复用执行环 rollback，仍走人审批/审计链）。

设计约束：
  - 默认关；关时 post_execute/observe 全为 no-op，零行为变化。
  - 只读隐式反馈的持久化信号，不调 LLM、不改 config 真值源。
  - 只写 data/posthoc_verification/audit.jsonl。异常全吞。
"""
from __future__ import annotations

import json
import os
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

_LOCK = threading.Lock()
_DIRNAME = "posthoc_verification"
_AUDIT = "audit.jsonl"


def _cfg(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    try:
        from fuguoai_core.utils import config_holder
        return (config if config is not None else config_holder.get_config()).get("posthoc_verification") or {}
    except Exception:
        return (config or {}).get("posthoc_verification") or {}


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


def _audit_path() -> str:
    return os.path.join(_dir(), _AUDIT)


def _append(event: Dict[str, Any]) -> bool:
    try:
        row = dict(event)
        row.setdefault("ts", int(time.time()))
        p = _audit_path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with _LOCK:
            with open(p, "a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        return True
    except Exception:
        return False


def post_execute(config: Optional[Dict[str, Any]], proposal_id: str,
                 mechanism: str, param: str, before_value: Any = None,
                 after_value: Any = None, device_id: str = "") -> bool:
    """execute 成功后登记一条待观察记录。"""
    if not enabled(config):
        return False
    try:
        c = _cfg(config)
        return _append({
            "action": "watch", "proposal_id": str(proposal_id),
            "mechanism": str(mechanism), "param": str(param),
            "before_value": before_value, "after_value": after_value,
            "device_id": str(device_id or "")[:80],
            "baseline": float(c.get("baseline", 0.5)),
            "min_samples": int(c.get("min_samples", 5)),
            "drop_threshold": float(c.get("drop_threshold", 0.3)),
            "samples": 0, "sum_score": 0.0,
        })
    except Exception:
        return False


def _read_all() -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    try:
        p = _audit_path()
        if not os.path.exists(p):
            return out
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except Exception:
                    pass
    except Exception:
        pass
    return out


def observe(config: Optional[Dict[str, Any]], score: float,
            device_id: str = "") -> Optional[Dict[str, Any]]:
    """喂入一轮隐式反馈分数（归一化到 [-1,1] 或 satisfaction 比例）。

    对每条 active watch（同设备或全局）累加样本；达到 min_samples 后判定：
      avg < baseline - drop_threshold → rollback 建议（不自动执行）。
    返回触发的建议记录（若有），否则 None。
    """
    if not enabled(config):
        return None
    try:
        rows = _read_all()
        # 从 progress 行恢复累计状态（watch 原始行不可变，累计写在 progress 行）
        latest: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            if r.get("action") == "watch_progress" and r.get("proposal_id"):
                latest[str(r["proposal_id"])] = r
        changed = False
        result: Optional[Dict[str, Any]] = None
        for r in rows:
            if r.get("action") != "watch" or r.get("status") in ("verdict_ok", "rollback_suggested"):
                continue
            pid = str(r.get("proposal_id", ""))
            prog = latest.get(pid)
            samples = int(prog.get("samples", 0)) if prog else 0
            total = float(prog.get("sum_score", 0.0)) if prog else 0.0
            if device_id and r.get("device_id") and r.get("device_id") != device_id:
                continue
            samples += 1
            total += float(score)
            need = int(r.get("min_samples", 5))
            if samples >= need:
                avg = total / samples
                base = float(r.get("baseline", 0.5))
                thr = float(r.get("drop_threshold", 0.3))
                ok = avg >= base - thr
                verdict = "verdict_ok" if ok else "rollback_suggested"
                suggestion = {
                    "action": verdict, "proposal_id": pid,
                    "mechanism": r.get("mechanism", ""), "param": r.get("param", ""),
                    "avg_score": round(avg, 4), "baseline": base, "samples": samples,
                }
                result = suggestion
                _append(suggestion)
            else:
                _append({"action": "watch_progress", "proposal_id": pid,
                         "samples": samples, "sum_score": round(total, 4), "status": "watching"})
            changed = True
        return result
    except Exception:
        return None


def needs_rollback(proposal_id: str = "") -> List[Dict[str, Any]]:
    """列出所有待人工确认的 rollback 建议。"""
    out: List[Dict[str, Any]] = []
    for r in _read_all():
        if r.get("action") == "rollback_suggested":
            if not proposal_id or r.get("proposal_id") == proposal_id:
                out.append(r)
    return out


def snapshot(config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    rows = _read_all()
    watches = sum(1 for r in rows if r.get("action") == "watch")
    suggestions = sum(1 for r in rows if r.get("action") == "rollback_suggested")
    ok = sum(1 for r in rows if r.get("action") == "verdict_ok")
    return {
        "enabled": enabled(config),
        "watches": watches, "rollback_suggested": suggestions, "verdict_ok": ok,
    }
