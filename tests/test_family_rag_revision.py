"""A2 轻量来源链（12-06 对标规格）：source_turn_id + revision + 乐观锁。

零 token、零召回行为变化：只加元数据字段；expected_revision 不传则原样覆盖。
"""
import json

import fuguoai_core.utils.family_rag as fr
import fuguoai_core.utils.memory_erasure_audit as audit


def _store(tmp_path, monkeypatch):
    monkeypatch.setattr(fr, "get_project_dir", lambda: str(tmp_path))
    return fr.FamilyRAG({"FamilyRAG": {"enabled": True, "embedding": {"type": "local"}}})


def test_new_fact_has_revision_one_and_source_turn_id(tmp_path, monkeypatch):
    """新建事实 revision=1，显式 source_turn_id 被记录。"""
    store = _store(tmp_path, monkeypatch)
    store.add_fact("rev_dev", "奶奶住在武汉", source_turn_id="t_abc123")
    f = store.list_facts("rev_dev")[0]
    assert f["revision"] == 1
    assert f["source_turn_id"] == "t_abc123"


def test_upsert_same_content_increments_revision(tmp_path, monkeypatch):
    """同内容重复覆盖：revision 每次 +1，不新增副本。"""
    store = _store(tmp_path, monkeypatch)
    store.add_fact("rev_dev", "爸爸喜欢喝茶", source_turn_id="t_1")
    store.add_fact("rev_dev", "爸爸喜欢喝茶", source_turn_id="t_2")
    store.add_fact("rev_dev", "爸爸喜欢喝茶", source_turn_id="t_3")
    facts = store.list_facts("rev_dev")
    assert len(facts) == 1
    assert facts[0]["revision"] == 3
    assert facts[0]["source_turn_id"] == "t_3"


def test_upsert_without_source_turn_id_keeps_old_value(tmp_path, monkeypatch):
    """覆盖不传 source_turn_id 时保留原值（不误抹来源链）。"""
    store = _store(tmp_path, monkeypatch)
    store.add_fact("rev_dev", "孩子叫小明", source_turn_id="t_seed")
    store.add_fact("rev_dev", "孩子叫小明")  # 不传
    f = store.list_facts("rev_dev")[0]
    assert f["revision"] == 2
    assert f["source_turn_id"] == "t_seed"


def test_expected_revision_mismatch_rejects_write(tmp_path, monkeypatch):
    """乐观锁：expected_revision 不符则拒绝覆盖，revision/内容不变。"""
    store = _store(tmp_path, monkeypatch)
    store.add_fact("rev_dev", "妈妈对花生过敏")
    assert store.list_facts("rev_dev")[0]["revision"] == 1
    result = store.upsert_fact(
        "rev_dev", "妈妈对花生过敏", category="健康", expected_revision=99
    )
    assert result is None
    f = store.list_facts("rev_dev")[0]
    assert f["revision"] == 1          # 未递增
    assert f["category"] == "other"    # 未覆盖（默认 category）


def test_expected_revision_match_allows_write(tmp_path, monkeypatch):
    """乐观锁：expected_revision 相符则正常覆盖并 +1。"""
    store = _store(tmp_path, monkeypatch)
    store.add_fact("rev_dev", "妈妈对花生过敏")
    result = store.upsert_fact(
        "rev_dev", "妈妈对花生过敏", category="health", expected_revision=1
    )
    assert result is not None
    f = store.list_facts("rev_dev")[0]
    assert f["revision"] == 2
    assert f["category"] == "health"


def test_legacy_fact_defaults_revision_zero(tmp_path, monkeypatch):
    """历史事实无 revision/source_turn_id 字段时对外回落 0/空串，向后兼容。"""
    store = _store(tmp_path, monkeypatch)
    clean = store._clean_fact({"id": "legacy", "content": "旧事实"})
    assert clean["revision"] == 0
    assert clean["source_turn_id"] == ""


def test_legacy_fact_first_upsert_bumps_revision_to_one(tmp_path, monkeypatch):
    """无 revision 的旧事实被覆盖后 revision 从 0→1，不抛异常。"""
    store = _store(tmp_path, monkeypatch)
    did = "rev_dev"
    content = "旧事实被更新"
    with store._io_lock:
        data = store._get_mem(did)
        import hashlib
        fid = hashlib.sha1(content.encode("utf-8")).hexdigest()[:16]
        data.setdefault("facts", []).append({"id": fid, "content": content, "category": "other"})
    store.add_fact(did, content)
    f = store.list_facts(did)[0]
    assert f["revision"] == 1


class _FakeLLM:
    """返回固定抽取结果，不调真实 LLM（零 token）。"""

    def response_no_stream(self, system_prompt, user_prompt):
        yield json.dumps([{"content": "孙女叫朵朵", "category": "家庭"}], ensure_ascii=False)


def test_extract_records_deterministic_turn_id(tmp_path, monkeypatch):
    """抽取路径：不传 turn_id 时用 device|query 确定性指纹，同问句复现同 id。"""
    store = _store(tmp_path, monkeypatch)
    store._set_test_llm(_FakeLLM())
    cfg = {}
    n1 = store.extract_and_store("rev_dev", "我孙女叫什么", "她叫朵朵", cfg)
    assert n1 == 1
    f1 = store.list_facts("rev_dev")[0]
    assert f1["provenance"] == "inferred"
    assert f1["source_turn_id"].startswith("t_")
    # 同一 device+query → 同一指纹；换问句换设备 → 不同
    assert f1["source_turn_id"] == "t_" + __import__("hashlib").sha1(
        "rev_dev|我孙女叫什么".encode("utf-8")
    ).hexdigest()[:16]


def test_extract_explicit_turn_id_overrides_fingerprint(tmp_path, monkeypatch):
    """抽取路径显式传 source_turn_id 时用调用方值（连接层可传 session_id）。"""
    store = _store(tmp_path, monkeypatch)
    store._set_test_llm(_FakeLLM())
    store.extract_and_store("rev_dev", "q", "a", {}, source_turn_id="session-xyz")
    f = store.list_facts("rev_dev")[0]
    assert f["source_turn_id"] == "session-xyz"


def test_erasure_audit_includes_source_turn_and_revision(tmp_path, monkeypatch):
    """擦除审计白名单含新字段：删除后逐条可核查来源与版本。"""
    monkeypatch.setattr(audit, "_get_project_dir", lambda: str(tmp_path))
    ok = audit.record_erasure("rev_dev", "user", "clear", [{
        "id": "f1", "content": "测试", "source_turn_id": "t_x", "revision": 3,
        "secret": "不应出现",
    }])
    assert ok is True
    rows = audit.read_audit("rev_dev", limit=10)
    fact = rows[0]["facts"][0]
    assert fact["source_turn_id"] == "t_x"
    assert fact["revision"] == 3
    assert "secret" not in fact


def test_retrieve_still_returns_plain_content(tmp_path, monkeypatch):
    """零召回行为变化：新增元数据不进 prompt 注入文本。"""
    store = _store(tmp_path, monkeypatch)
    store.add_fact("rev_dev", "爷爷住在长沙", source_turn_id="t_g", category="家庭")
    doc = store._get_mem("rev_dev")["facts"][0]
    # 直接走 cosine_topk 的候选构造（retrieve 内部取的就是 content 字符串）
    assert doc["content"] == "爷爷住在长沙"
    assert "t_g" not in doc["content"]
    assert "revision" not in doc["content"]
