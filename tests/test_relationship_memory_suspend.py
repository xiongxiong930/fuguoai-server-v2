"""关系终止的家庭记忆软挂起/精确恢复：不删数据、只还原带标记的条目。"""
import os
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fuguoai_core.utils import family_rag as fr


@pytest.fixture
def store(tmp_path, monkeypatch):
    # _BASE_DIR 是类属性；get_project_dir 由 FamilyRAG.__init__ 调用 → 打桩到 tmp
    monkeypatch.setattr(fr, "get_project_dir", lambda: str(tmp_path))
    # 用内存 embedding，避免拉起真实 provider
    s = fr.FamilyRAG.__new__(fr.FamilyRAG)
    s.enabled = True
    s.conflict_sim = 0.9
    s.conflict_dup_sim = 0.98
    s.min_score = 0.0
    s._dir = os.path.join(str(tmp_path), "data", "family_rag")
    s._mem = {}
    import threading
    s._io_lock = threading.RLock()
    s._migrate_lock = threading.Lock()
    s._emb_type = "test"
    s._test_llm = None
    return s


def _seed(store, did="d1"):
    with store._io_lock:
        store._mem[did] = {"facts": [
            {"id": "a", "content": "明说的事实", "active": True},
            {"id": "b", "content": "待核纠错候选", "active": False,
             "pending_correction": True},
            {"id": "c", "content": "被软淘汰的对端", "active": False,
             "superseded_by": "a"},
        ]}
    store._save(did, store._mem[did])


def test_suspend_only_active(store):
    _seed(store)
    n = store.suspend_all("d1", "u1")
    assert n == 1
    facts = {f["id"]: f for f in store.list_facts("d1")}
    assert facts["a"]["active"] is False
    assert facts["a"]["suspend_reason"] == "relationship_termination"
    assert facts["a"]["suspend_by"] == "u1"
    # 本来 inactive 的不动、不写挂起标记（_clean_fact 统一输出空串）
    assert facts["b"]["suspend_reason"] == ""
    assert facts["c"]["suspend_reason"] == ""
    assert facts["b"]["active"] is False and facts["c"]["active"] is False


def test_restore_precise_rollback(store):
    _seed(store)
    store.suspend_all("d1", "u1")
    n = store.restore_all("d1", "u2")
    assert n == 1
    facts = {f["id"]: f for f in store.list_facts("d1")}
    assert facts["a"]["active"] is True
    assert facts["a"]["suspend_reason"] == ""
    assert facts["a"]["suspend_by"] == ""
    assert facts["a"]["suspend_ts"] == 0
    # 关键：本来 inactive 的不能被误转正
    assert facts["b"]["active"] is False
    assert facts["c"]["active"] is False


def test_restore_idempotent(store):
    _seed(store)
    store.suspend_all("d1")
    assert store.restore_all("d1") == 1
    assert store.restore_all("d1") == 0  # 第二次 no-op


def test_retrieve_excludes_suspended(store):
    _seed(store)
    store.suspend_all("d1")
    # retrieve 的过滤条件是 active=True（family_rag.py:951）：挂起事实必然不进 prompt。
    # 这里直接验过滤后的候选集，避免触发 embedding provider。
    from fuguoai_core.utils.family_rag import normalize_device_id
    did = normalize_device_id("d1")
    visible = [f for f in store._get_mem(did).get("facts", [])
               if f.get("active", True)]
    assert all(f.get("id") != "a" for f in visible)
    assert len(visible) == 0  # b/c 本来就是 inactive


def test_data_not_deleted(store):
    _seed(store)
    store.suspend_all("d1")
    # 物理仍在：3 条都在，只是 active 变化
    assert len(store.list_facts("d1")) == 3
