"""方向C 回归门禁单测：golden set 退化拦截 + 默认关放行。"""
import os, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fuguoai_core.utils import self_evolution_sandbox as sb
TMP = tempfile.mkdtemp(prefix="evo-gate-")
sb._get_project_dir = lambda: TMP + os.sep
from fuguoai_core.utils import regression_gate as rg


def cfg(on=True, candidate_floor=1.0):
    return {
        "inference_routing": {"enabled": True, "default_decision": "local", "local_max_chars": 40},
        "regression_gate": {
        "enabled": on, "pass_rate_floor": candidate_floor,
        "golden": {
            "inference_routing": [
                {"query": "今天天气怎么样", "field": "decision", "expect": "cloud"},
                {"query": "聊八卦", "field": "decision", "expect": "local"},
                {"query": "详细分析这个问题", "field": "decision", "expect": "cloud"},
            ]
        }
    }}


def test_default_off_pass():
    ok, why, _ = rg.gate_check(cfg(False), "inference_routing", {"default_decision": "cloud"})
    assert ok and why == "gate_disabled"


def test_no_golden_pass():
    c = {"regression_gate": {"enabled": True}}
    ok, why, _ = rg.gate_check(c, "unknown_mech", {})
    assert ok and why == "no_golden"


def test_gate_no_regression():
    # 不改决策的参数 → 通过率不变 → 放行
    ok, why, detail = rg.gate_check(cfg(), "inference_routing", {"local_max_chars": 50}, "p1")
    assert ok, (why, detail)
    assert detail["before"] == detail["after"]


def test_gate_blocks_regression(monkeypatch):
    # 强制候选通过率下降：patch pass rate 让 after < before
    c = cfg()
    calls = {"n": 0}
    orig = rg._pass_rate
    def fake(conf, mech, golden):
        calls["n"] += 1
        return 1.0 if calls["n"] == 1 else 0.33
    monkeypatch.setattr(rg, "_pass_rate", fake)
    ok, why, detail = rg.gate_check(c, "inference_routing", {"default_decision": "local"}, "p2")
    assert not ok and why == "regression"
    assert detail["after"] < detail["before"]


def test_snapshot():
    s = rg.snapshot(cfg())
    assert s["enabled"] and "inference_routing" in s["golden_mechs"]
