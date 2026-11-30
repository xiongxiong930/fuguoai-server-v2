"""方向B 事后效果回验单测：观察窗判定 + 自动 rollback 建议 + 默认关 no-op。"""
import os, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fuguoai_core.utils import self_evolution_sandbox as sb
TMP = tempfile.mkdtemp(prefix="evo-posthoc-")
sb._get_project_dir = lambda: TMP + os.sep
from fuguoai_core.utils import posthoc_verification as pv


def cfg(on=True, **kw):
    d = {"enabled": on, "baseline": 0.8, "min_samples": 3, "drop_threshold": 0.3}
    d.update(kw)
    return {"posthoc_verification": d}


def test_default_off_noop():
    c = cfg(False)
    assert pv.post_execute(c, "p1", "family_rag", "min_score") is False
    assert pv.observe(c, 0.1, "d1") is None


def test_watch_good_no_rollback():
    c = cfg()
    pv.post_execute(c, "p-good", "family_rag", "min_score", 0.5, 0.4, "d1")
    for _ in range(3):
        pv.observe(c, 0.9, "d1")  # 高于 baseline-threshold=0.5
    assert pv.needs_rollback("p-good") == []
    s = pv.snapshot(c)
    assert s["verdict_ok"] >= 1


def test_watch_bad_suggests_rollback():
    c = cfg()
    pv.post_execute(c, "p-bad", "family_rag", "min_score", 0.5, 0.4, "d2")
    for _ in range(3):
        pv.observe(c, 0.1, "d2")  # 远低于基线
    needs = pv.needs_rollback("p-bad")
    assert len(needs) >= 1 and needs[-1]["action"] == "rollback_suggested"
    assert needs[-1]["avg_score"] < 0.5


def test_device_isolation():
    c = cfg()
    pv.post_execute(c, "p-iso", "family_rag", "min_score", 0.5, 0.4, "dA")
    pv.observe(c, 0.1, "dB")  # 别的设备不该喂进 dA 的观察窗
    assert pv.needs_rollback("p-iso") == []
