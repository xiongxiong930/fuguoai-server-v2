"""卡位C 记忆可信层：provenance（明说 vs 抽取）+ confidence 可核查。"""
import fuguoai_core.utils.family_rag as fr


def _store(tmp_path, monkeypatch, prov_cfg=None):
    monkeypatch.setattr(fr, "get_project_dir", lambda: str(tmp_path))
    cfg = {"FamilyRAG": {"enabled": True, "embedding": {"type": "local"}}}
    if prov_cfg is not None:
        cfg["FamilyRAG"]["provenance"] = prov_cfg
    return fr.FamilyRAG(cfg)


def test_explicit_fact_defaults_to_full_confidence(tmp_path, monkeypatch):
    """管理页/明说录入默认 explicit=1.0。"""
    store = _store(tmp_path, monkeypatch)
    assert store.add_fact("prov_dev", "妈妈对花生过敏")
    fact = store.list_facts("prov_dev")[0]
    assert fact["provenance"] == "explicit"
    assert fact["confidence"] == 1.0


def test_inferred_fact_is_low_confidence_and_keeps_source_query(tmp_path, monkeypatch):
    """LLM 抽取标 inferred、confidence 降权、记录触发问句。"""
    store = _store(tmp_path, monkeypatch, {"enabled": True, "inferred_confidence": 0.55})
    assert store.add_fact(
        "prov_dev", "爸爸喜欢喝茶",
        provenance="inferred", source_query="我爸爸爱喝茶吗",
    )
    fact = store.list_facts("prov_dev")[0]
    assert fact["provenance"] == "inferred"
    assert fact["confidence"] == 0.55
    assert fact["source_query"] == "我爸爸爱喝茶吗"


def test_explicit_overwrite_upgrades_inferred_but_not_reverse(tmp_path, monkeypatch):
    """同一事实：明说覆盖抽取→升级 explicit；抽取再覆盖明说→不降级。"""
    store = _store(tmp_path, monkeypatch, {"enabled": True, "inferred_confidence": 0.4})
    store.add_fact("prov_dev", "孩子叫小明", provenance="inferred", source_query="q1")
    assert store.list_facts("prov_dev")[0]["provenance"] == "inferred"

    # 用户明说覆盖 → 升级
    store.add_fact("prov_dev", "孩子叫小明", provenance="explicit")
    f = store.list_facts("prov_dev")[0]
    assert f["provenance"] == "explicit" and f["confidence"] == 1.0

    # 抽取再覆盖 → 保持 explicit，不降级
    store.add_fact("prov_dev", "孩子叫小明", provenance="inferred", source_query="q2")
    f = store.list_facts("prov_dev")[0]
    assert f["provenance"] == "explicit" and f["confidence"] == 1.0


def test_legacy_fact_without_provenance_reads_as_explicit(tmp_path, monkeypatch):
    """历史事实无 provenance 字段时对外回落 explicit/1.0，向后兼容。"""
    store = _store(tmp_path, monkeypatch)
    clean = store._clean_fact({"id": "legacy", "content": "旧事实"})
    assert clean["provenance"] == "explicit"
    assert clean["confidence"] == 1.0


def test_invalid_provenance_falls_back_to_explicit(tmp_path, monkeypatch):
    """非法 provenance 值一律回落 explicit，不污染数据。"""
    store = _store(tmp_path, monkeypatch)
    store.add_fact("prov_dev", "合法回落测试", provenance="garbage")
    assert store.list_facts("prov_dev")[0]["provenance"] == "explicit"
