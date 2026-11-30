"""方向A 进化安全护栏单测：红线硬拦截 + 血缘 + 默认关放行。"""
import os, sys, tempfile, json
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fuguoai_core.utils import self_evolution_sandbox as sb

TMP = tempfile.mkdtemp(prefix="evo-guard-")
sb._get_project_dir = lambda: TMP + os.sep  # 隔离 data/ 到临时目录

from fuguoai_core.utils import evolution_guard as eg


def cfg(on=True):
    return {"evolution_guard": {
        "enabled": on,
        "red_lines": {"server": ["auth_key"], "*": ["jwt_secret"]},
    }}


def test_default_off_pass():
    c = {"evolution_guard": {"enabled": False, "red_lines": {"server": ["auth_key"]}}}
    assert eg.is_red_line(c, "server", "auth_key") is False
    ok, why = eg.guard_execute(c, {"mechanism": "server", "param": "auth_key"})
    assert ok and why == "guard_disabled"


def test_redline_block():
    c = cfg()
    assert eg.is_red_line(c, "server", "auth_key") is True
    assert eg.is_red_line(c, "any", "jwt_secret") is True   # 通配
    assert eg.is_red_line(c, "server", "min_score") is False
    ok, why = eg.guard_execute(c, {"mechanism": "server", "param": "auth_key", "proposal_id": "p1"})
    assert not ok and why == "red_line"


def test_propose_guard_and_lineage():
    c = cfg()
    ok, why = eg.guard_propose(c, {"mechanism": "family_rag", "param": "min_score",
                                    "proposal_id": "p2", "source": "implicit", "reason": "test"})
    assert ok and why == "ok"
    rows = eg.lineage("p2")
    assert any(r.get("action") == "lineage" for r in rows)


def test_snapshot():
    s = eg.snapshot(cfg())
    assert s["enabled"] is True and s["red_line_params"] >= 2
    assert s["audit_events"] >= 1
