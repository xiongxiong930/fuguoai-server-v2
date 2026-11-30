"""集成测试：A/C 护栏真的接入 execute（不只是单元函数）。"""
import os, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fuguoai_core.utils import self_evolution_sandbox as sb
TMP = tempfile.mkdtemp(prefix="evo-integration-")
sb._get_project_dir = lambda: TMP + os.sep
from fuguoai_core.utils import trusted_execution as te


def base_config(on_guard=False, redlines=None, golden=None):
    return {
        "self_evolution_sandbox": {
            "enabled": True, "auto_apply": False,
            "boundaries": {"family_rag": {"min_score": {"min": 0.3, "max": 0.7}}},
        },
        "evolution_guard": {"enabled": on_guard, "red_lines": redlines or {}},
        "regression_gate": {"enabled": False, "golden": golden or {}},
        "inference_routing": {"enabled": True, "default_decision": "local", "local_max_chars": 40},
    }


def approved_proposal(c, param="min_score", value=0.42, mech="family_rag"):
    p = sb.propose(c, "d1", mech, param, value, before_value=0.5)
    assert p, "propose failed"
    te.approve(c, p["proposal_id"], "tok", "tester")
    return p["proposal_id"]


def test_execute_blocked_by_redline(monkeypatch):
    c = base_config(on_guard=True, redlines={"family_rag": ["min_score"]})
    pid = approved_proposal(c)
    # propose 阶段没被护栏拦（护栏只在 execute），approve 成功；execute 应被红线拒
    result = te.execute(c, pid)
    assert result is None
    ok, effective = te.get_effective_value("family_rag", "min_score")
    assert not ok


def test_execute_ok_when_guard_off():
    c = base_config(on_guard=False)
    pid = approved_proposal(c)
    result = te.execute(c, pid)
    assert result and result["action"] == "executed"
    ok, val = te.get_effective_value("family_rag", "min_score")
    assert ok and val == 0.42
