"""L5 可信自演化沙盒：边界内提议、默认不落地、全审计可回滚。"""
import fuguoai_core.utils.self_evolution_sandbox as ses


OFF = {"self_evolution_sandbox": {"enabled": False}}
ON = {"self_evolution_sandbox": {
    "enabled": True,
    "auto_apply": False,
    "boundaries": {
        "proactive": {"silence_threshold_s": {"min": 300, "max": 7200}},
        "family_rag": {"min_score": {"min": 0.3, "max": 0.7}},
    },
}}


def test_disabled_rejects_all_writes(tmp_path, monkeypatch):
    monkeypatch.setattr(ses, "_get_project_dir", lambda: str(tmp_path))
    assert ses.propose(OFF, "d1", "proactive", "silence_threshold_s", 3600) is None
    assert ses.enabled(OFF) is False


def test_propose_within_boundary_is_proposed_not_applied(tmp_path, monkeypatch):
    monkeypatch.setattr(ses, "_get_project_dir", lambda: str(tmp_path))
    p = ses.propose(ON, "d1", "proactive", "silence_threshold_s", 3600,
                    before_value=900, reason="用户嫌太吵")
    assert p is not None
    assert p["status"] == "proposed"
    assert p["auto_applied"] is False
    assert p["proposed_value"] == 3600
    assert p["boundary"] == {"min": 300, "max": 7200}


def test_propose_out_of_boundary_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(ses, "_get_project_dir", lambda: str(tmp_path))
    assert ses.propose(ON, "d1", "proactive", "silence_threshold_s", 99999) is None
    assert ses.propose(ON, "d1", "family_rag", "min_score", -1) is None
    assert ses.propose(ON, "d1", "proactive", "silence_threshold_s", "abc") is None


def test_undeclared_mechanism_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(ses, "_get_project_dir", lambda: str(tmp_path))
    assert ses.propose(ON, "d1", "prompt", "system", "hack") is None
    assert ses.propose(ON, "d1", "family_rag", "secret_key", 0.5) is None


def test_apply_always_denied_framework_only(tmp_path, monkeypatch):
    monkeypatch.setattr(ses, "_get_project_dir", lambda: str(tmp_path))
    assert ses.apply(ON, "prop_xxx") is None
    rows = ses.read_audit()
    assert any(r.get("action") == "apply_denied" for r in rows)


def test_audit_is_append_only_and_readable(tmp_path, monkeypatch):
    monkeypatch.setattr(ses, "_get_project_dir", lambda: str(tmp_path))
    ses.propose(ON, "d1", "family_rag", "min_score", 0.5, before_value=0.4)
    ses.rollback(ON, "prop_x")
    rows = ses.read_audit()
    actions = [r.get("action") for r in rows]
    assert "proposed" in actions and "rollback" in actions
    # 新→旧：rollback 在 proposed 之前
    assert actions.index("rollback") < actions.index("proposed")


def test_snapshot_reports_l5_capability_and_boundaries(tmp_path, monkeypatch):
    monkeypatch.setattr(ses, "_get_project_dir", lambda: str(tmp_path))
    s = ses.snapshot(ON, "d1")
    assert s["enabled"] is True
    assert s["auto_apply"] is False
    assert s["l5_capable"] is True
    assert len(s["boundaries"]) == 2
    assert ses.snapshot(OFF)["l5_capable"] is False
