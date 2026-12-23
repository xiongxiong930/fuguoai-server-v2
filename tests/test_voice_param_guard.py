"""语音参数自动落地安全护栏测试。

锁定：
  - 默认关：所有 API no-op，零行为变化
  - 白名单：LLM 参数(temperature/model)一律拒绝
  - clamp：值钳到 (min,max)；单次改幅超 max_step 拒绝
  - 设备豁免：豁免设备不清洗、不落地
  - 独立判据：样本不足/负面率过高/改善不足 → 不出建议；达标出建议且不自动生效
  - 落地助手：只写白名单+已存在属性，不新建无关属性
  - 与 LLM 晋升隔离：本模块不碰 ab_promotion
"""
import types

from fuguoai_core.utils import voice_param_guard as G


def _on(**over):
    cfg = {"enabled": True}
    cfg.update(over)
    return {"voice_param_guard": cfg}


def _off():
    return {"voice_param_guard": {"enabled": False}}


# ---------- 默认关 ----------
def test_default_off_sanitize_empty():
    assert G.sanitize(_off(), {"tts_segment_min_chars": 20}) == {}


def test_default_off_propose_none():
    assert G.check_and_propose(_off(), "tts_segment_min_chars", 20, 30,
                               {"samples": 100, "gap_before": 3.0, "gap_after": 1.0}) is None


def test_default_off_apply_empty():
    tts = types.SimpleNamespace(tts_segment_min_chars=30)
    assert G.write_instance_attrs({"tts": tts}, {"tts_segment_min_chars": 20}, _off()) == []
    assert tts.tts_segment_min_chars == 30


# ---------- 白名单 ----------
def test_llm_params_rejected():
    safe = G.sanitize(_on(), {"temperature": 0.9, "model": "gpt-x",
                              "tts_segment_min_chars": 25})
    assert "temperature" not in safe and "model" not in safe
    assert safe == {"tts_segment_min_chars": 25.0}


def test_whitelist_exact():
    assert set(G.WHITELIST) == {"tts_segment_min_chars", "first_sentence_min_chars",
                                "min_score", "vad_silence_sec"}


# ---------- clamp ----------
def test_clamp_to_bounds():
    assert G.clamp_value("tts_segment_min_chars", 999) == 60.0
    assert G.clamp_value("tts_segment_min_chars", -5) == 10.0
    assert G.clamp_value("min_score", 0.4) == 0.4


def test_non_whitelist_clamp_none():
    assert G.clamp_value("temperature", 0.9) is None
    assert G.clamp_value("tts_segment_min_chars", "abc") is None


def test_step_limit_reject_big_jump():
    # 当前 30，提案 60 超过 max_step=10 → 丢弃
    safe = G.sanitize(_on(), {"tts_segment_min_chars": 60},
                      current={"tts_segment_min_chars": 30})
    assert safe == {}


def test_step_limit_within_keeps():
    # 当前 30，提案 38 (差8<=10) → 保留
    safe = G.sanitize(_on(), {"tts_segment_min_chars": 38},
                      current={"tts_segment_min_chars": 30})
    assert safe == {"tts_segment_min_chars": 38.0}


# ---------- 设备豁免 ----------
def test_exempt_device_sanitize_empty():
    cfg = _on(exempt_devices=["dev_x"])
    assert G.sanitize(cfg, {"tts_segment_min_chars": 25}, device_id="dev_x") == {}


def test_exempt_device_propose_none():
    cfg = _on(exempt_devices=["dev_x"])
    assert G.check_and_propose(cfg, "tts_segment_min_chars", 20, 30,
                               {"samples": 100, "gap_before": 3, "gap_after": 1},
                               device_id="dev_x") is None


def test_exempt_device_apply_empty():
    cfg = _on(exempt_devices=["dev_x"])
    tts = types.SimpleNamespace(tts_segment_min_chars=30)
    assert G.write_instance_attrs({"tts": tts}, {"tts_segment_min_chars": 20},
                                  cfg, device_id="dev_x") == []
    assert tts.tts_segment_min_chars == 30


# ---------- 独立判据门槛 ----------
def _stats(**over):
    s = {"samples": 50, "gap_before": 3.0, "gap_after": 1.0,
         "satisfaction_before": 2.5, "satisfaction_after": 3.5, "hard_neg_rate": 0.1}
    s.update(over)
    return s


def test_propose_gap_gain_ok(monkeypatch):
    monkeypatch.setattr(G, "_append", lambda e: True)
    rec = G.check_and_propose(_on(), "tts_segment_min_chars", 20, 30, _stats())
    assert rec and rec["action"] == "proposed"
    assert rec["status"] == "proposed_pending_human"
    assert rec["gap_gain"] == 2.0


def test_propose_too_few_samples(monkeypatch):
    monkeypatch.setattr(G, "_append", lambda e: True)
    assert G.check_and_propose(_on(), "tts_segment_min_chars", 20, 30,
                               _stats(samples=10)) is None


def test_propose_high_neg_veto(monkeypatch):
    monkeypatch.setattr(G, "_append", lambda e: True)
    assert G.check_and_propose(_on(), "tts_segment_min_chars", 20, 30,
                               _stats(hard_neg_rate=0.5)) is None


def test_propose_no_improvement(monkeypatch):
    monkeypatch.setattr(G, "_append", lambda e: True)
    assert G.check_and_propose(_on(), "tts_segment_min_chars", 20, 30,
                               _stats(gap_before=2.0, gap_after=1.9,
                                      satisfaction_before=3.0, satisfaction_after=3.05)) is None


def test_propose_satisfaction_gain_only(monkeypatch):
    monkeypatch.setattr(G, "_append", lambda e: True)
    rec = G.check_and_propose(_on(), "min_score", 0.3, 0.5,
                              _stats(gap_before=1.0, gap_after=1.0,
                                     satisfaction_before=2.0, satisfaction_after=2.8))
    assert rec and rec["sat_gain"] == 0.8


def test_propose_llm_param_rejected(monkeypatch):
    monkeypatch.setattr(G, "_append", lambda e: True)
    assert G.check_and_propose(_on(), "temperature", 0.9, 0.7, _stats()) is None


# ---------- 落地助手 ----------
def test_apply_only_existing_whitelist_attrs(monkeypatch):
    monkeypatch.setattr(G, "_append", lambda e: True)
    tts = types.SimpleNamespace(tts_segment_min_chars=30)
    rag = types.SimpleNamespace(min_score=0.5)
    applied = G.write_instance_attrs(
        {"tts": tts, "family_rag": rag},
        {"tts_segment_min_chars": 25, "min_score": 0.3, "temperature": 0.9},
        _on(),
    )
    assert set(applied) == {"tts_segment_min_chars", "min_score"}
    assert tts.tts_segment_min_chars == 25
    assert abs(rag.min_score - 0.3) < 1e-6
    assert not hasattr(tts, "temperature")


def test_apply_does_not_create_attr(monkeypatch):
    monkeypatch.setattr(G, "_append", lambda e: True)
    tts = types.SimpleNamespace()  # 无 tts_segment_min_chars 属性
    applied = G.write_instance_attrs({"tts": tts}, {"tts_segment_min_chars": 25}, _on())
    assert applied == []
    assert not hasattr(tts, "tts_segment_min_chars")


def test_snapshot_shape():
    s = G.snapshot(_on())
    assert s["enabled"] is True
    assert "tts_segment_min_chars" in s["whitelist"]
    assert "proposals" in s and "applied" in s


# ---------- 只读接线（变化驱动，人在回路） ----------
def _reset_windows(monkeypatch):
    monkeypatch.setattr(G, "_WINDOWS", {})


def test_feedback_proposal_disabled_no_state(monkeypatch):
    _reset_windows(monkeypatch)
    conn = types.SimpleNamespace(_tts_turn_max_gap=1.0)
    assert G.maybe_propose_from_feedback(_off(), "dev-a", 3.0, [], conn) is None
    assert G._WINDOWS == {}


def test_feedback_proposal_steady_state_no_noise(monkeypatch):
    _reset_windows(monkeypatch)
    monkeypatch.setattr(G, "_append", lambda e: True)
    cfg = _on(min_samples=10)
    conn = types.SimpleNamespace(_tts_turn_max_gap=0.5)
    for i in range(40):
        assert G.maybe_propose_from_feedback(cfg, "dev-steady", 3.0, [], conn) is None


def test_feedback_proposal_change_triggered_audited(monkeypatch):
    _reset_windows(monkeypatch)
    captured = []
    monkeypatch.setattr(G, "_append", lambda e: captured.append(e) or True)
    cfg = _on(min_samples=10)
    cfg["tts_segment_min_chars"] = 20
    # 变化前：30 字 / 段间隔 3.5s / 满意度 2.5
    old_cfg = dict(cfg)
    old_cfg["tts_segment_min_chars"] = 30
    conn_old = types.SimpleNamespace(_tts_turn_max_gap=3.5)
    for _ in range(12):
        G.maybe_propose_from_feedback(old_cfg, "dev-ab", 2.5, [], conn_old)
    # 变化后：20 字 / 段间隔 1.0s / 满意度 3.5
    conn_new = types.SimpleNamespace(_tts_turn_max_gap=1.0)
    rec = None
    for _ in range(12):
        rec = G.maybe_propose_from_feedback(cfg, "dev-ab", 3.5, [], conn_new)
    assert rec is not None
    assert rec["status"] == "proposed_pending_human"
    assert rec["param"] == "tts_segment_min_chars"
    assert rec["current_value"] == 20 and rec["proposed_value"] == 10
    assert rec["gap_gain"] > 2.0 and rec["sat_gain"] > 0.9
    assert captured and captured[-1]["action"] == "proposed"
    # 只读：绝不写实例属性
    assert not hasattr(conn_new, "tts_segment_min_chars") or conn_new.tts_segment_min_chars == 1.0


def test_feedback_proposal_high_neg_veto(monkeypatch):
    _reset_windows(monkeypatch)
    monkeypatch.setattr(G, "_append", lambda e: True)
    cfg = _on(min_samples=10)
    cfg["tts_segment_min_chars"] = 20
    old_cfg = dict(cfg)
    old_cfg["tts_segment_min_chars"] = 30
    conn_old = types.SimpleNamespace(_tts_turn_max_gap=3.5)
    for _ in range(12):
        G.maybe_propose_from_feedback(old_cfg, "dev-neg", 2.5, [], conn_old)
    conn_new = types.SimpleNamespace(_tts_turn_max_gap=1.0)
    rec = None
    for _ in range(12):
        rec = G.maybe_propose_from_feedback(cfg, "dev-neg", 3.5, ["bargein"], conn_new)
    assert rec is None


def test_feedback_proposal_exempt_device(monkeypatch):
    _reset_windows(monkeypatch)
    cfg = _on(exempt_devices=["dev-vip"])
    conn = types.SimpleNamespace(_tts_turn_max_gap=1.0)
    assert G.maybe_propose_from_feedback(cfg, "dev-vip", 3.0, [], conn) is None
    assert G._WINDOWS == {}


def test_feedback_proposal_step_bounded(monkeypatch):
    _reset_windows(monkeypatch)
    monkeypatch.setattr(G, "_append", lambda e: True)
    cfg = _on(min_samples=10)
    cfg["tts_segment_min_chars"] = 20
    old_cfg = dict(cfg)
    old_cfg["tts_segment_min_chars"] = 60
    conn_old = types.SimpleNamespace(_tts_turn_max_gap=3.5)
    for _ in range(12):
        G.maybe_propose_from_feedback(old_cfg, "dev-step", 2.5, [], conn_old)
    conn_new = types.SimpleNamespace(_tts_turn_max_gap=1.0)
    rec = None
    for _ in range(12):
        rec = G.maybe_propose_from_feedback(cfg, "dev-step", 3.5, [], conn_new)
    assert rec is not None
    assert abs(rec["proposed_value"] - rec["current_value"]) <= 10.0


def test_zero_hard_neg_rate_not_vetoed(monkeypatch):
    """0.0 是合法零负面率，不得被 `or 1.0` 误判为缺省而否决。"""
    monkeypatch.setattr(G, "_append", lambda e: True)
    rec = G.check_and_propose(
        _on(min_samples=10), "tts_segment_min_chars", 10, 20,
        {"samples": 30, "gap_before": 3.0, "gap_after": 1.0, "hard_neg_rate": 0.0},
    )
    assert rec is not None and rec["status"] == "proposed_pending_human"
    assert rec["hard_neg_rate"] == 0.0
