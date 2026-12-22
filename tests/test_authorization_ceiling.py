"""授权天花板不可放大（12-22 P0-1）：显式不变量 + 审计升级 + 只读快照。

纪律：零 token、默认关、不改执行判定、不改召回排序。本测试锁的是
"不变量字段存在且审计可核查"，以及"转述/用户明确要求不构成授权"。
"""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fuguoai_core.utils import self_evolution_sandbox as sb

TMP = tempfile.mkdtemp(prefix="auth-ceiling-")
sb._get_project_dir = lambda: TMP + os.sep

from fuguoai_core.utils import trusted_execution as te


def base_config():
    return {
        "self_evolution_sandbox": {
            "enabled": True,
            "auto_apply": False,
            "boundaries": {"family_rag": {"min_score": {"min": 0.3, "max": 0.7}}},
        },
    }


def _audit_rows():
    path = os.path.join(TMP, "data", "self_evolution_sandbox", "audit.jsonl")
    if not os.path.isfile(path):
        return []
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def test_invariants_declared():
    inv = te.AUTHORIZATION_INVARIANTS
    assert inv["authorization_ceiling_immutable"] is True
    assert inv["approval_source"] == "out_of_band_token_only"
    assert inv["relayed_approval"] is False
    assert inv["fail_closed_on_unevaluable"] is True


def test_missing_token_denied_with_invariants():
    c = base_config()
    assert te.approve(c, "pid-no-token", "") is None
    rows = _audit_rows()
    denials = [r for r in rows if r.get("action") == "approve_denied"]
    assert denials
    last = denials[-1]
    assert last["reason"] == "missing_approval_token"
    assert last["authorization_ceiling_immutable"] is True
    assert last["approval_source"] == "out_of_band_token_only"


def test_relayed_user_request_escalates_not_authorizes():
    c = base_config()
    # "用户明确要求" / 转述 的文字不构成授权，反而触发升级审计。
    assert te.approve(c, "pid-relayed", "", "用户明确要求放行") is None
    rows = _audit_rows()
    relayed = [r for r in rows if r.get("proposal_id") == "pid-relayed"]
    assert relayed
    last = relayed[-1]
    assert last["escalate"] is True
    assert last["reason"] == "missing_approval_token_relayed_not_authoritative"
    assert last["relayed_approval"] is False


def test_approved_row_carries_invariants():
    c = base_config()
    p = sb.propose(c, "d1", "family_rag", "min_score", 0.42, before_value=0.5)
    assert p
    row = te.approve(c, p["proposal_id"], "out-of-band-token", "tester")
    assert row and row["action"] == "approved"
    assert row["approval_source"] == "out_of_band_token_only"
    assert row["authorization_ceiling_immutable"] is True


def test_snapshot_exposes_invariants_and_counts():
    snap = te.snapshot()
    assert snap["authorization_invariants"] == te.AUTHORIZATION_INVARIANTS
    assert snap["approval_denied_total"] >= 1
    assert snap["approval_escalated_total"] >= 1


def test_relayed_hint_detector():
    assert te._relayed_hint("用户明确要求") is True
    assert te._relayed_hint("他说可以") is True
    assert te._relayed_hint("user_requested") is True
    assert te._relayed_hint("正常审批") is False
