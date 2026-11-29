"""proactive 家庭记忆触发：把矛盾/纠错变成主动发起源。"""
import pytest


class _FakeStore:
    def __init__(self, conflicts=None, pending=None):
        self.conflicts = conflicts or []
        self.pending = pending or []

    def get_conflicts(self, device_id):
        return self.conflicts

    def list_pending_corrections(self, device_id):
        return self.pending


def _make_engine(tmp_path, monkeypatch, store):
    import fuguoai_core.utils.family_rag as fr
    import fuguoai_core.utils.proactive_engine as pe

    monkeypatch.setattr(fr, "get_family_rag", lambda: store)
    pe.ProactiveStore._BASE_DIR = str(tmp_path)
    eng = pe.ProactiveEngine()
    dev = "family_probe"
    eng.set_config(dev, {
        "enabled": True,
        "triggers": {"time": False, "silence": False, "random": False, "family": True},
    })
    return eng, dev


def test_default_cfg_enables_family_trigger():
    from fuguoai_core.utils.proactive_engine import ProactiveStore

    cfg = ProactiveStore._default_cfg()
    assert cfg["triggers"]["family"] is True


def test_conflict_becomes_proactive_candidate(tmp_path, monkeypatch):
    store = _FakeStore([{
        "pair": ["a", "b"],
        "facts": [
            {"id": "a", "content": "爸爸对花粉过敏"},
            {"id": "b", "content": "爸爸不对花粉过敏"},
        ],
    }])
    eng, dev = _make_engine(tmp_path, monkeypatch, store)
    cands = eng.evaluate(dev)
    hit = [c for c in cands if c.reason == "family_conflict"]
    assert len(hit) == 1
    assert "对不上" in hit[0].text
    assert hit[0].score == 0.65


def test_pending_correction_becomes_proactive_candidate(tmp_path, monkeypatch):
    store = _FakeStore([], [{"id": "corr_1", "content": "爸爸不对花粉过敏"}])
    eng, dev = _make_engine(tmp_path, monkeypatch, store)
    cands = eng.evaluate(dev)
    hit = [c for c in cands if c.reason == "family_correction"]
    assert len(hit) == 1
    assert "确认" in hit[0].text
    assert hit[0].score == 0.6
