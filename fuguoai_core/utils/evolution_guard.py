"""方向A：进化安全护栏（零 token，默认关）。

问题（misevolution / BadEvolve，2026-11 行业实证）：
  会积累经验的自进化 agent，安全拒绝率可从 99.4% 掉到 54.4%、攻击成功率
  0.6%→20.6%；攻击者往「进化任务」混投毒任务，agent 会把后门写进自己的技能。
  L5 沙盒只挡「未在 boundaries 声明的 (mechanism,param)」，但已声明边界里的
  安全红线参数（auth/鉴权/隐私开关/安全门限）仍可能被提案改掉。

做法（用户可配置红线，硬于 boundaries）：
  1. red_lines: {"mechanism": ["param", ...]} —— 命中即任何提案/执行/回滚都拒绝；
     未声明宽泛通配 "*:auth_key" 这类按 param 名全局红线。
  2. 提案血缘追溯：每条 propose 记录 source/approver/reason/父提案，
     审计 append-only，可回答「这条改动谁提的、谁批的、依据什么」。
  3. guard_execute(config, proposal_id)：在 trusted_execution.execute 之前调用，
     命中红线 → 拒绝并审计，不改 overrides。

设计约束：
  - 默认关（enabled=false）；关时 guard_* 一律放行（零行为变化）。
  - 只写 data/evolution_guard/audit.jsonl，不碰 config 真值源。
  - 全部异常吞，任何故障不影响主链路。
"""
from __future__ import annotations

import json
import os
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

_LOCK = threading.Lock()
_DIRNAME = "evolution_guard"
_AUDIT = "audit.jsonl"


def _cfg(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    try:
        from fuguoai_core.utils import config_holder
        return (config if config is not None else config_holder.get_config()).get("evolution_guard") or {}
    except Exception:
        return (config or {}).get("evolution_guard") or {}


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


def _red_lines(config: Optional[Dict[str, Any]]) -> Dict[str, List[str]]:
    raw = _cfg(config).get("red_lines") or {}
    out: Dict[str, List[str]] = {}
    try:
        for mech, params in raw.items():
            if isinstance(params, (list, tuple)):
                out[str(mech)] = [str(p) for p in params]
            elif isinstance(params, str):
                out[str(mech)] = [params]
    except Exception:
        pass
    return out


def is_red_line(config: Optional[Dict[str, Any]], mechanism: str, param: str) -> bool:
    """是否命中安全红线（未开护栏时返回 False=放行）。"""
    if not enabled(config):
        return False
    lines = _red_lines(config)
    if "*" in lines and str(param) in lines.get("*", []):
        return True
    return str(param) in lines.get(str(mechanism), [])


def guard_propose(config: Optional[Dict[str, Any]], proposal: Dict[str, Any]) -> Tuple[bool, str]:
    """提案前检查：命中红线 → 拒绝。返回 (放行?, 原因)。"""
    if not enabled(config):
        return True, "guard_disabled"
    try:
        mech = str(proposal.get("mechanism", ""))
        param = str(proposal.get("param", ""))
        if is_red_line(config, mech, param):
            _append({"action": "propose_denied", "proposal_id": proposal.get("proposal_id", ""),
                     "mechanism": mech, "param": param, "reason": "red_line"})
            return False, "red_line"
        # 血缘：把来源/理由一并审计（propose 模块本身也会记，这里补一条独立可查的）
        _append({"action": "lineage", "proposal_id": proposal.get("proposal_id", ""),
                 "mechanism": mech, "param": param,
                 "source": str(proposal.get("source", ""))[:120],
                 "device_id": str(proposal.get("device_id", ""))[:80],
                 "reason": str(proposal.get("reason", ""))[:240]})
        return True, "ok"
    except Exception:
        return True, "guard_error_fail_open"


def guard_execute(config: Optional[Dict[str, Any]], proposal: Dict[str, Any]) -> Tuple[bool, str]:
    """execute 前硬检查：命中红线 → 拒绝。失败安全（fail-closed on red line）。"""
    if not enabled(config):
        return True, "guard_disabled"
    try:
        mech = str(proposal.get("mechanism", ""))
        param = str(proposal.get("param", ""))
        if is_red_line(config, mech, param):
            _append({"action": "execute_denied", "proposal_id": proposal.get("proposal_id", ""),
                     "mechanism": mech, "param": param, "reason": "red_line"})
            return False, "red_line"
        return True, "ok"
    except Exception:
        # 执行是高风险动作：护栏自身异常时 fail-closed（拒绝执行）
        _append({"action": "execute_denied", "reason": "guard_error_fail_closed"})
        return False, "guard_error_fail_closed"


def lineage(proposal_id: str, limit: int = 200) -> List[Dict[str, Any]]:
    """查一条提案的血缘（谁提的/谁批的/依据），倒序。"""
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
                    ev = json.loads(line)
                except Exception:
                    continue
                if not proposal_id or ev.get("proposal_id") == proposal_id:
                    out.append(ev)
        return list(reversed(out))[:limit]
    except Exception:
        return out


def snapshot(config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    lines = _red_lines(config)
    try:
        p = _audit_path()
        total = sum(1 for ln in open(p, "r", encoding="utf-8", errors="replace") if ln.strip()) \
            if os.path.exists(p) else 0
    except Exception:
        total = 0
    return {
        "enabled": enabled(config),
        "red_line_mechs": len(lines),
        "red_line_params": sum(len(v) for v in lines.values()),
        "audit_events": total,
    }
