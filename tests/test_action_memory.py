"""行动→记忆回写：主动动作结果回流为降权提案（只进沙盒 proposed 区）。"""
import fuguoai_core.utils.action_memory as am


CFG = {
    "action_memory": {"enabled": True, "min_samples": 3, "ignore_rate_floor": 0.6,
                      "response_window_sec": 180},
    "self_evolution_sandbox": {
        "enabled": True, "auto_apply": False,
        "boundaries": {"proactive": {"topic_demote_factor": {"min": 0.0, "max": 1.0}}},
    },
}
OFF = {"action_memory": {"enabled": False}}


def _seed(did, topic, now):
    am._append([
        {"ts": now, "device_id": did, "event": "emitted", "topic": topic, "reason": "silence"},
        {"ts": now + 10, "device_id": did, "event": "emitted", "topic": topic, "reason": "silence"},
        {"ts": now + 20, "device_id": did, "event": "emitted", "topic": topic, "reason": "silence"},
    ])


def test_disabled_records_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(am, "_get_project_dir", lambda: str(tmp_path))
    assert am.record_emitted(OFF, "d1", "silence", "topic_a") is False
    assert am._load_events() == []


def test_signals_count_ignored_vs_responded(tmp_path, monkeypatch):
    monkeypatch.setattr(am, "_get_project_dir", lambda: str(tmp_path))
    now = 1700000000
    _seed("d1", "topic_a", now)
    # 一次响应（落在前两条窗口内），第三条被忽略
    am.record_response(CFG, "d1", "", ts=now + 12)
    sigs = am.signals("d1", CFG)
    a = next(s for s in sigs if s["topic"] == "topic_a")
    assert a["emitted"] == 3
    assert a["responded"] == 1
    assert a["ignored"] == 2
    assert a["ignore_rate"] == round(2 / 3, 4)


def test_propose_demotion_only_when_threshold_met(tmp_path, monkeypatch):
    monkeypatch.setattr(am, "_get_project_dir", lambda: str(tmp_path))
    now = 1700000000
    _seed("d1", "ignored_topic", now)  # 3/3 忽略 → 触发降权
    _seed("d1", "ok_topic", now)
    for i in range(3):
        am.record_response(CFG, "d1", "ok_topic", ts=now + 5 + i * 10)  # 带 topic 配到 ok_topic
    props = am.maybe_propose_demotion(CFG, "d1")
    assert len(props) == 1
    p = props[0]
    assert p["mechanism"] == "proactive" and p["param"] == "topic_demote_factor"
    assert p["proposed_value"] == 0.0  # 忽略率1.0 → 降权因子0.0
    assert p["status"] == "proposed" and p["auto_applied"] is False
    assert "ignored_topic" in p["reason"]


def test_propose_denied_without_sandbox_boundary(tmp_path, monkeypatch):
    monkeypatch.setattr(am, "_get_project_dir", lambda: str(tmp_path))
    now = 1700000000
    _seed("d1", "topic_a", now)
    cfg_no_boundary = {
        "action_memory": {"enabled": True, "min_samples": 3, "ignore_rate_floor": 0.6},
        "self_evolution_sandbox": {"enabled": True, "boundaries": {}},
    }
    assert am.maybe_propose_demotion(cfg_no_boundary, "d1") == []


def test_below_min_samples_no_proposal(tmp_path, monkeypatch):
    monkeypatch.setattr(am, "_get_project_dir", lambda: str(tmp_path))
    am._append([{"ts": 1700000000, "device_id": "d1", "event": "emitted", "topic": "low"}])
    assert am.maybe_propose_demotion(CFG, "d1") == []
