"""方向D 能力侵蚀监控 + 受保护记忆单测。"""
import os, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fuguoai_core.utils import self_evolution_sandbox as sb
TMP = tempfile.mkdtemp(prefix="evo-erosion-")
sb._get_project_dir = lambda: TMP + os.sep
from fuguoai_core.utils import ability_erosion as ae


def cfg(on=True, **kw):
    d = {"enabled": on, "protect_after": 3, "trend_window": 4, "erosion_drop": 0.2}
    d.update(kw)
    return {"ability_erosion": d}


def test_default_off_noop():
    c = cfg(False)
    assert ae.protect_confirmed(c, "d1", "f1") is False
    assert ae.monitor(c, "ir", 0.1) is None


def test_protect_after_threshold():
    c = cfg()
    # 3 次确认前不受保护
    ae.protect_confirmed(c, "d1", "f-x", "confirm1")
    ae.protect_confirmed(c, "d1", "f-x", "confirm2")
    assert ae.is_protected("f-x") is False
    ae.protect_confirmed(c, "d1", "f-x", "confirm3")
    assert ae.is_protected("f-x") is True
    s = ae.snapshot(c)
    assert s["protected_facts"] >= 1


def test_monitor_erosion_alert():
    c = cfg(trend_window=4, erosion_drop=0.2)
    for rate in (1.0, 0.9, 0.85, 0.7):  # 单调下降且总跌幅 0.3
        alert = ae.monitor(c, "family_rag", rate, "d1")
    assert alert is not None and alert["action"] == "erosion_alert"
    assert len(ae.alerts()) >= 1


def test_monitor_no_alert_on_stable():
    c = cfg(trend_window=4)
    for rate in (1.0, 0.95, 1.0, 0.98):
        alert = ae.monitor(c, "stable_mech", rate, "d1")
    assert alert is None
