"""FamilyRAG 记忆状态层集成：retrieve_structured / register_derived_from / snapshot，
以及最关键的零回归——原 retrieve() 行为完全不变。"""
import os
import sys
import threading

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fuguoai_core.utils import family_rag as fr


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(fr, "get_project_dir", lambda: str(tmp_path))
    s = fr.FamilyRAG.__new__(fr.FamilyRAG)
    s.enabled = True
    s.top_k = 5
    s.min_score = 0.0
    s.rel_gap = 0.0
    s.intent_gate = False
    s.decay_enabled = False
    s.provenance_enabled = True
    s.conflict_detect = False
    s._dir = os.path.join(str(tmp_path), "data", "family_rag")
    s._mem = {}
    s._io_lock = threading.RLock()
    s._migrate_lock = threading.Lock()
    s._migrate_ts = {}
    s._emb_type = "test"
    s._test_llm = None

    # 确定性 embedding：不同 content 给不同正交向量，top-k 可预测
    class _Emb:
        type_key = "test"

        def embed(self, texts):
            out = []
            for t in texts:
                t = str(t)
                if "海滩" in t:
                    v = [1.0, 0.0, 0.0]
                elif "徒步" in t:
                    v = [0.0, 1.0, 0.0]
                elif "过敏" in t:
                    v = [0.0, 0.0, 1.0]
                else:
                    v = [0.5, 0.5, 0.0]
                out.append(v)
            return out

    s.embedding = _Emb()
    return s


def _seed(store, did="d1"):
    with store._io_lock:
        store._mem[did] = {"facts": [
            {"id": "now", "content": "现在喜欢海滩", "active": True,
             "vec": [1.0, 0.0, 0.0], "emb_type": "test", "ts": 2000000000},
            {"id": "old", "content": "以前喜欢徒步", "active": False,
             "superseded_by": ["now"], "vec": [0.0, 1.0, 0.0],
             "emb_type": "test", "ts": 1000000000},
            {"id": "susp", "content": "被挂起的事", "active": False,
             "suspend_reason": "relationship_termination",
             "vec": [0.5, 0.5, 0.0], "emb_type": "test", "ts": 1500000000},
            {"id": "pend", "content": "待核纠错", "active": False,
             "pending_correction": True, "vec": [0.0, 0.0, 1.0],
             "emb_type": "test", "ts": 1500000000},
        ]}
    store._save(did, store._mem[did])


def test_retrieve_unchanged_active_only(store):
    """零回归：原 retrieve 仍只返 active=True 的 content 字符串。"""
    _seed(store)
    got = store.retrieve("d1", "海滩")
    assert got == ["现在喜欢海滩"]
    assert all(isinstance(x, str) for x in got)


def test_retrieve_structured_expands_former(store):
    _seed(store)
    entries = store.retrieve_structured("d1", "海滩")
    by_id = {e["id"]: e for e in entries}
    assert by_id["now"]["role"] == "current"
    assert by_id["old"]["role"] == "former"  # 沿 supersede 边召回历史
    assert "susp" not in by_id and "pend" not in by_id  # 挂起/纠错永不召回


def test_retrieve_structured_conservative_drops_former(store):
    _seed(store)
    entries = store.retrieve_structured("d1", "海滩", include_former=False)
    assert all(e["role"] != "former" for e in entries)


def test_register_derived_from_and_stale(store):
    _seed(store)
    assert store.register_derived_from("d1", "now", ["old"]) is True
    # old 是 former/hidden 源 → now 被标 stale（源已陈旧，派生不可信）
    snap = store.memory_state_snapshot("d1")
    assert snap["stale"] >= 1
    # old.superseded_by=[now] 1 条 + now.derived_from=[old] 1 条 = 2
    assert snap["edges"] == 2


def test_register_derived_from_missing_fact(store):
    _seed(store)
    assert store.register_derived_from("d1", "not-exist", ["old"]) is False


def test_memory_state_snapshot_counts(store):
    _seed(store)
    snap = store.memory_state_snapshot("d1")
    assert snap["counts"]["current"] == 1
    assert snap["counts"]["former"] == 1
    assert snap["counts"]["hidden"] == 2  # susp + pend
    assert snap["total"] == 4


def test_fail_soft_empty_device(store):
    assert store.retrieve_structured("none", "x") == []
    assert store.memory_state_snapshot("none")["total"] == 0
