"""L5 可信自演化沙盒（11月范式·卡位A）：边界内修订自身机制，可审计可回滚。

为什么这是定义级领先
--------------------
9 校 126 页综述（2026-11）给出 L0–L5 持续在线分级，L5 = "在用户划定边界内
修订自身工作机制"。119 个系统里 L5 只有 5 项研究、**没有任何产品达到**。
我们已有 ab_promotion 的 veto 护栏 + global_experience 的 proposed 只读建议
+ self_evolution_health 可观测 API，三者拼起来正好是 L5 的底座——本模块把它
收口成一个显式的、可审计、可回滚的"沙盒"。

硬约束（守先别固，逐条不可违）
------------------------------
  - **默认全关**：``self_evolution_sandbox.enabled=false`` 时所有写操作拒绝；
  - **用户划边界**：只有配置 ``boundaries`` 白名单里声明的 (mechanism, param)
    且 propose 值落在其 min/max 内，才允许生成提案；未声明一律拒绝；
  - **只提议不落地**：``propose()`` 生成 status=proposed 的提案 + before/after
    快照，绝不直接改 config / prompt / 任何机制参数；``apply()`` 接口预留但
    本轮恒拒绝（auto_applied 恒 false），采纳是人工决定；
  - **可回滚**：每条提案记 before 快照，``rollback()`` 恢复到 before；
  - **全审计**：propose / approve / rollback / reject 全部 append-only 写
    ``data/self_evolution_sandbox/audit.jsonl``；
  - **零 token**：纯本地读写，不调 LLM；异常全吞，绝不阻塞主流程。

配置示例（config.yaml / data/.config.yaml）
-------------------------------------------
  self_evolution_sandbox:
    enabled: false            # 默认关
    auto_apply: false         # 恒 false；本轮即使 true 也拒绝实际落地
    boundaries:               # 用户划定的可修订边界，未列的一律不可改
      proactive:
        silence_threshold_s: {min: 300, max: 7200}
      family_rag:
        min_score: {min: 0.3, max: 0.7}
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from typing import Any, Dict, List, Optional

_DIRNAME = "self_evolution_sandbox"
_AUDIT = "audit.jsonl"
_WRITE_LOCK = threading.Lock()


def _get_project_dir() -> str:
    try:
        from fuguoai_config.config_loader import get_project_dir
        return get_project_dir()
    except Exception:
        return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _cfg(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    try:
        return (config or {}).get("self_evolution_sandbox", {}) or {}
    except Exception:
        return {}


def enabled(config: Optional[Dict[str, Any]]) -> bool:
    try:
        return bool(_cfg(config).get("enabled", False))
    except Exception:
        return False


def _boundary(cfg: Dict[str, Any], mechanism: str, param: str) -> Optional[Dict[str, Any]]:
    """取 (mechanism,param) 的边界声明；未声明返回 None（=不可修订）。"""
    try:
        mech = (cfg.get("boundaries") or {}).get(str(mechanism))
        if not isinstance(mech, dict):
            return None
        b = mech.get(str(param))
        return b if isinstance(b, dict) else None
    except Exception:
        return None


def _in_boundary(value: Any, boundary: Dict[str, Any]) -> bool:
    """校验 propose 值是否为数字且落在 [min,max] 内。"""
    try:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False
        v = float(value)
        lo = float(boundary.get("min", float("-inf")))
        hi = float(boundary.get("max", float("inf")))
        return lo <= v <= hi
    except Exception:
        return False


def _audit_path() -> str:
    return os.path.join(_get_project_dir(), "data", _DIRNAME, _AUDIT)


def _append_audit(event: Dict[str, Any]) -> bool:
    """append-only 审计写入；异常吞掉返回 False，绝不阻塞。"""
    try:
        row = dict(event)
        row.setdefault("ts", int(time.time()))
        p = _audit_path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with _WRITE_LOCK:
            with open(p, "a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        return True
    except Exception:
        return False


def read_audit(limit: int = 200) -> List[Dict[str, Any]]:
    """只读最近 N 条审计记录（新→旧）。异常返回 []。"""
    try:
        p = _audit_path()
        if not os.path.exists(p):
            return []
        rows = []
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except Exception:
                    continue
        return list(reversed(rows))[:max(1, int(limit))]
    except Exception:
        return []


def propose(config: Optional[Dict[str, Any]], device_id: str,
            mechanism: str, param: str, proposed_value: Any,
            before_value: Any = None, reason: str = "", source: str = "") -> Optional[Dict[str, Any]]:
    """生成一条边界内的机制修订提案（status=proposed，绝不落地）。

    返回提案 dict，或 None（关闭 / 越界 / 参数非法 / 异常）。

    - 必须 enabled=true；
    - (mechanism,param) 必须在 boundaries 白名单声明；
    - proposed_value 必须落在声明的 min/max 内；
    - proposal_id 由内容+设备+时间 sha1 生成，可追溯、去重。
    """
    if not enabled(config):
        return None
    try:
        cfg = _cfg(config)
        b = _boundary(cfg, mechanism, param)
        if b is None or not _in_boundary(proposed_value, b):
            _append_audit({
                "action": "rejected", "device_id": str(device_id or ""),
                "mechanism": str(mechanism), "param": str(param),
                "proposed_value": proposed_value, "reason": "out_of_boundary_or_undeclared",
            })
            return None
        seed = f"{device_id}|{mechanism}|{param}|{proposed_value}|{int(time.time())}"
        pid = "prop_" + hashlib.sha1(seed.encode("utf-8")).hexdigest()[:12]
        proposal = {
            "proposal_id": pid,
            "device_id": str(device_id or ""),
            "mechanism": str(mechanism),
            "param": str(param),
            "before_value": before_value,
            "proposed_value": proposed_value,
            "boundary": {"min": b.get("min"), "max": b.get("max")},
            "reason": str(reason or "")[:200],
            "source": str(source or "")[:60],
            "status": "proposed",
            "auto_applied": False,
            "applied_at": 0,
            "rolled_back_at": 0,
            "ts": int(time.time()),
        }
        _append_audit({"action": "proposed", **proposal})
        return proposal
    except Exception:
        return None


def apply(config: Optional[Dict[str, Any]], proposal_id: str) -> Optional[Dict[str, Any]]:
    """预留落地接口——本轮恒拒绝（守先别固）。

    未来若要支持"边界内自动修订"，需用户显式授权 + 单独的落地策略模块，
    且必须保留 before 快照供 rollback。当前任何调用都只记审计并返回 None。
    """
    _append_audit({
        "action": "apply_denied", "proposal_id": str(proposal_id or ""),
        "reason": "L5_sandbox_framework_only_no_auto_apply",
    })
    return None


def rollback(config: Optional[Dict[str, Any]], proposal_id: str) -> Optional[Dict[str, Any]]:
    """记录回滚意图（本轮未落地过，故只记审计，返回 before 快照占位）。

    真实落地能力开放后，本函数负责把 param 恢复为 before_value 并标记
    rolled_back_at；当前框架阶段只保证"回滚意图可审计"。
    """
    if not enabled(config):
        return None
    try:
        row = {
            "action": "rollback", "proposal_id": str(proposal_id or ""),
            "note": "framework_only_no_applied_value_to_restore",
        }
        _append_audit(row)
        return row
    except Exception:
        return None


def snapshot(config: Optional[Dict[str, Any]], device_id: str = "") -> Dict[str, Any]:
    """只读快照：能力状态 + 边界声明 + 最近审计。供体检 API / CLI 消费。"""
    cfg = _cfg(config)
    boundaries = cfg.get("boundaries") or {}
    try:
        declared = [
            {"mechanism": str(m), "param": str(p), "min": (b or {}).get("min"),
             "max": (b or {}).get("max")}
            for m, params in boundaries.items() if isinstance(params, dict)
            for p, b in params.items() if isinstance(b, dict)
        ]
    except Exception:
        declared = []
    return {
        "enabled": enabled(config),
        "auto_apply": bool(cfg.get("auto_apply", False)),
        "l5_capable": enabled(config) and bool(declared),
        "boundaries": declared,
        "audit_recent": read_audit(50),
        "device_id": str(device_id or ""),
    }
