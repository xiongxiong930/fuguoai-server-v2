"""记忆→感知时机门：记忆决定此刻该不该主动开口。默认关、零 token、只挡主动。"""
import datetime

import fuguoai_core.utils.family_rag as fr
import fuguoai_core.utils.memory_timing_gate as mtg

ON = {"memory_timing_gate": {
    "enabled": True,
    "sensitive_keywords": ["去世", "离婚", "住院"],
    "sensitive_categories": ["health", "loss"],
    "downrank_factor": 0.3,
    "quiet_after_hour": 22,
    "quiet_before_hour": 8,
}}
OFF = {"memory_timing_gate": {"enabled": False}}
NOON = int(datetime.datetime(2026, 11, 29, 12, 0, 0).timestamp())
NIGHT = int(datetime.datetime(2026, 11, 29, 23, 0, 0).timestamp())


def test_disabled_always_allow():
    assert mtg.evaluate(OFF, "d1", "family_conflict", "爸爸去世了", ts=NOON) == ("allow", 1.0)


def test_sensitive_keyword_suppressed():
    assert mtg.evaluate(ON, "d1", "silence_regression", "最近身体还好吗，住院了没", ts=NOON) == ("suppress", 0.0)


def test_family_trigger_at_night_deferred():
    assert mtg.evaluate(ON, "d1", "family_conflict", "两件事对不上", ts=NIGHT) == ("defer", 0.0)


def test_non_family_trigger_at_night_not_deferred():
    # 深夜只 defer 家庭记忆类主动，普通沉默回归不拦（低负担：不一刀切）
    assert mtg.evaluate(ON, "d1", "silence_regression", "最近还好吗", ts=NIGHT) == ("allow", 1.0)


def test_family_trigger_sensitive_category_downrank(monkeypatch):
    class _FakeStore:
        def list_facts(self, did):
            return [{"content": "爸爸有高血压", "category": "health"}]

    monkeypatch.setattr(fr, "get_family_rag", lambda: _FakeStore())
    decision, factor = mtg.evaluate(ON, "d1", "family_correction", "想确认一下这件事", ts=NOON)
    assert decision == "downrank" and factor == 0.3


def test_family_trigger_normal_category_allowed(monkeypatch):
    class _FakeStore:
        def list_facts(self, did):
            return [{"content": "喜欢喝茶", "category": "preference"}]

    monkeypatch.setattr(fr, "get_family_rag", lambda: _FakeStore())
    assert mtg.evaluate(ON, "d1", "family_correction", "想确认一下", ts=NOON) == ("allow", 1.0)
