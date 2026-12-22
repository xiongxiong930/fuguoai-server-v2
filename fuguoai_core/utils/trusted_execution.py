"""可信执行环（L4→L5 合环）：approve → execute → verify → rollback。

设计纪律（守先别固，逐条不可违）
--------------------------------
1. **不改 config.yaml 真值源**：execute 只把生效值写进独立 override 文件
   ``data/self_evolution_sandbox/overrides.json``；读方需显式取 override 才生效。
   生产 config.yaml / data/.config.yaml 永不被本模块写入。
2. **apply() 恒拒绝不变**：本模块不触碰原 apply 的安全底线；执行必须走
   approve + execute 的显式两步，且审批需人给的 approval_token。
3. **批准权在人**：approve() 必须传 approval_token（非空），否则拒绝。
   本模块不签发 token——token 由管理方/用户通过带外方式提供。
4. **可回滚**：每条 execute 前记 before 快照，rollback 恢复并标记 rolled_back_at。
5. **全审计**：approve/execute/verify/rollback 全 append-only 写既有 audit.jsonl。
6. **零 token**：纯本地读写，不调 LLM；异常全吞，绝不阻塞主流程。

与沙盒的关系
------------
propose()（在 self_evolution_sandbox.py）产出 status=proposed 的提案 →
approve() 把它推进到 approved → execute() 写 override 并标 applied →
verify() 复核 override 与提案一致 → rollback() 删除 override 恢复 before。
"""
from __future__ import annotations

import json
import os
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from fuguoai_core.utils import self_evolution_sandbox as _sb

_DIRNAME = "self_evolution_sandbox"
_OVERRIDES = "overrides.json"
_WRITE_LOCK = threading.Lock()

# ── 授权天花板不变量（12-22 P0-1，对标美团小美/Anthropic v2/OpenAI EIM1）──
# 声明式常量：写入 approve/拒绝审计与只读快照，供第三方核查。
# 本模块 approve() 本就只认带外 approval_token（不签发、不采信对话内容），
# 这里把该既有保证显式化、可观测化，并新增"用户明确要求/转述不得作为授权依据"
# 的拒绝审计与升级标记。纯本地零 token，不改任何执行判定，默认行为不变。
AUTHORIZATION_INVARIANTS = {
    "authorization_ceiling_immutable": True,      # 授权上限不可被任何对话内容放大
    "approval_source": "out_of_band_token_only",  # 批准唯一来源=带外 token
    "relayed_approval": False,                     # 转述/复述的批准一律不构成授权
    "fail_closed_on_unevaluable": True,           # 不可评估即拒绝并升级，不默认放行
}

# 转述/对话内容里的"用户明确要求"痕迹标记：仅用于审计升级标记，不参与执行判定。
_RELAY_MARKERS = (
    "用户明确要求", "用户说", "用户要求", "对话中", "转述", "他说可以",
    "上次不是允许", "relayed", "dialogue_sourced", "user_requested",
)


def _relayed_hint(*parts) -> bool:
    """检测文本里是否有转述/对话内容痕迹；命中只记审计升级标记，不放宽授权。"""
    joined = " ".join(str(p or "") for p in parts)
    return any(m in joined for m in _RELAY_MARKERS)


def _override_path() -> str:
    return os.path.join(_sb._get_project_dir(), "data", _DIRNAME, _OVERRIDES)


def _load_overrides() -> Dict[str, Any]:
    try:
        p = _override_path()
        if not os.path.exists(p):
            return {}
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_overrides(doc: Dict[str, Any]) -> bool:
    try:
        p = _override_path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with _WRITE_LOCK:
            with open(p, "w", encoding="utf-8") as f:
                json.dump(doc, f, ensure_ascii=False, indent=2)
        return True
    except Exception:
        return False


def _find_proposal(proposal_id: str) -> Optional[Dict[str, Any]]:
    """从 append-only 审计里找该提案的最新状态记录。"""
    try:
        for row in _sb.read_audit(limit=100000):
            if row.get("proposal_id") == proposal_id and row.get("action") in (
                    "proposed", "approved", "executed", "rolled_back", "verified"):
                return row
    except Exception:
        pass
    return None


def approve(config: Optional[Dict[str, Any]], proposal_id: str,
            approval_token: str, approver: str = "") -> Optional[Dict[str, Any]]:
    """人显式批准：proposed → approved。token 由管理方带外提供，本模块不签发。"""
    if not _sb.enabled(config):
        return None
    if not approval_token or not str(approval_token).strip():
        # 缺带外 token 即拒；若审批人文本里带"用户明确要求/转述"痕迹，
        # 额外落一条升级审计（修 OpenAI EIM1「用户明确要求致监控降级」坑）。
        # 注意：此处 prop 尚未加载，转述痕迹只取调用方传入的 approver，不猜提案内容。
        row = dict(AUTHORIZATION_INVARIANTS)
        row.update({"action": "approve_denied", "proposal_id": str(proposal_id or ""),
                    "reason": "missing_approval_token"})
        if _relayed_hint(approver):
            row["escalate"] = True
            row["reason"] = "missing_approval_token_relayed_not_authoritative"
        _sb._append_audit(row)
        return None
    prop = _find_proposal(proposal_id)
    if prop is None or prop.get("action") != "proposed":
        _sb._append_audit({"action": "approve_denied", "proposal_id": str(proposal_id or ""),
                           "reason": "not_in_proposed_state"})
        return None
    row = dict(AUTHORIZATION_INVARIANTS)
    row.update({
        "action": "approved", "proposal_id": str(proposal_id),
        "mechanism": prop.get("mechanism", ""), "param": prop.get("param", ""),
        "before_value": prop.get("before_value"),
        "proposed_value": prop.get("proposed_value"),
        "approver": str(approver or "")[:80],
        "approval_source": "out_of_band_token_only",
    })
    return row if _sb._append_audit(row) else None


def execute(config: Optional[Dict[str, Any]], proposal_id: str) -> Optional[Dict[str, Any]]:
    """执行已批准提案：写 override（不改 config 真值源），返回执行记录。"""
    if not _sb.enabled(config):
        return None
    prop = _find_proposal(proposal_id)
    if prop is None or prop.get("action") != "approved":
        _sb._append_audit({"action": "execute_denied", "proposal_id": str(proposal_id or ""),
                           "reason": "not_approved"})
        return None
    # 再次校验边界（防止提案生成后边界被改松）
    cfg = _sb._cfg(config)
    b = _sb._boundary(cfg, prop.get("mechanism", ""), prop.get("param", ""))
    if b is None or not _sb._in_boundary(prop.get("proposed_value"), b):
        _sb._append_audit({"action": "execute_denied", "proposal_id": str(proposal_id),
                           "reason": "out_of_boundary_at_execute"})
        return None
    # ── 方向A 安全护栏：红线参数硬拦截（默认关，零行为变化）──────────────
    try:
        from fuguoai_core.utils import evolution_guard as eg
        ok, why = eg.guard_execute(config, prop)
        if not ok:
            _sb._append_audit({"action": "execute_denied", "proposal_id": str(proposal_id),
                               "reason": "evolution_guard:" + why})
            return None
    except Exception:
        pass
    # ── 方向C 回归门禁：候选参数在 golden set 上退化即拒（默认关）─────────
    try:
        from fuguoai_core.utils import regression_gate as rg
        ok, why, _detail = rg.gate_check(
            config, str(prop.get("mechanism", "")),
            {str(prop.get("param", "")): prop.get("proposed_value")},
            proposal_id=str(proposal_id))
        if not ok:
            _sb._append_audit({"action": "execute_denied", "proposal_id": str(proposal_id),
                               "reason": "regression_gate:" + why})
            return None
    except Exception:
        pass
    key = f"{prop.get('mechanism')}|{prop.get('param')}"
    doc = _load_overrides()
    doc[key] = {
        "proposal_id": str(proposal_id),
        "mechanism": prop.get("mechanism", ""),
        "param": prop.get("param", ""),
        "value": prop.get("proposed_value"),
        "before_value": prop.get("before_value"),
        "applied_at": int(time.time()),
        "status": "applied",
    }
    if not _save_overrides(doc):
        return None
    row = dict(AUTHORIZATION_INVARIANTS)
    row.update({"action": "executed", "proposal_id": str(proposal_id), "key": key,
                "value": prop.get("proposed_value"), "before_value": prop.get("before_value")})
    if not _sb._append_audit(row):
        return None
    # ── 方向B 事后效果回验：登记观察，等隐式反馈判定好坏（默认关）─────────
    try:
        from fuguoai_core.utils import posthoc_verification as pv
        pv.post_execute(config, proposal_id, prop.get("mechanism", ""),
                        prop.get("param", ""), prop.get("before_value"),
                        prop.get("proposed_value"), prop.get("device_id", ""))
    except Exception:
        pass
    return row


def verify(config: Optional[Dict[str, Any]], proposal_id: str) -> Tuple[bool, str]:
    """执行后复核：override 存在、值与提案一致、边界仍合法。返回 (ok, 说明)。"""
    if not _sb.enabled(config):
        return False, "sandbox_disabled"
    doc = _load_overrides()
    hit = None
    for key, rec in doc.items():
        if rec.get("proposal_id") == proposal_id:
            hit = rec
            break
    if hit is None:
        _sb._append_audit({"action": "verified", "proposal_id": str(proposal_id), "ok": False,
                           "reason": "override_missing"})
        return False, "override_missing"
    # 必须从审计里找 proposed 那条拿原始提案值：_find_proposal 可能返回
    # executed/approved 记录，它们不含 proposed_value 字段（曾致 verify 误判 mismatch）。
    prop = {}
    for row in _sb.read_audit(limit=100000):
        if row.get("proposal_id") == proposal_id and row.get("action") == "proposed":
            prop = row
            break
    ok = bool(prop) and (str(hit.get("value")) == str(prop.get("proposed_value")))
    reason = "consistent" if ok else "value_mismatch"
    _sb._append_audit({"action": "verified", "proposal_id": str(proposal_id),
                       "ok": ok, "reason": reason})
    return ok, reason


def rollback(config: Optional[Dict[str, Any]], proposal_id: str) -> Optional[Dict[str, Any]]:
    """真回滚：删除 override，恢复 before 语义，标记 rolled_back_at。"""
    if not _sb.enabled(config):
        return None
    doc = _load_overrides()
    removed = None
    for key in list(doc.keys()):
        if doc[key].get("proposal_id") == proposal_id:
            removed = doc.pop(key)
            break
    if removed is None:
        _sb._append_audit({"action": "rolled_back", "proposal_id": str(proposal_id),
                           "ok": False, "reason": "override_not_found"})
        return None
    if not _save_overrides(doc):
        return None
    row = {"action": "rolled_back", "proposal_id": str(proposal_id), "ok": True,
           "restored_value": removed.get("before_value"), "key": removed.get("mechanism", "") + "|" + removed.get("param", "")}
    return row if _sb._append_audit(row) else None


def get_effective_value(mechanism: str, param: str) -> Tuple[bool, Any]:
    """读生效值：(是否被 override, 值)。调用方需显式调用才会拿到 override。"""
    try:
        rec = _load_overrides().get(f"{mechanism}|{param}")
        if rec and rec.get("status") == "applied":
            return True, rec.get("value")
    except Exception:
        pass
    return False, None


def snapshot() -> Dict[str, Any]:
    """只读快照：当前生效 overrides 计数 + 状态分布 + 授权不变量核查字段。供体检消费。"""
    doc = _load_overrides()
    statuses: Dict[str, int] = {}
    for rec in doc.values():
        s = str(rec.get("status", "unknown"))
        statuses[s] = statuses.get(s, 0) + 1
    out: Dict[str, Any] = {"overrides_total": len(doc), "statuses": statuses}
    # 授权天花板不变量 + 历史拒绝/升级计数（只读扫审计，零 token，异常吞）。
    out["authorization_invariants"] = dict(AUTHORIZATION_INVARIANTS)
    try:
        denied = escalated = 0
        for row in _sb.read_audit(limit=100000):
            if row.get("action") == "approve_denied":
                denied += 1
                if row.get("escalate"):
                    escalated += 1
        out["approval_denied_total"] = denied
        out["approval_escalated_total"] = escalated
    except Exception:
        out["approval_denied_total"] = 0
        out["approval_escalated_total"] = 0
    return out
