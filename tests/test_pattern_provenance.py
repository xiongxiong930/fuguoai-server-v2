"""纹样确权链：生成即登记、可追溯原纹样、授权门。默认关。"""
import fuguoai_core.utils.pattern_provenance as pp

ON = {"pattern_provenance": {"enabled": True}}
OFF = {"pattern_provenance": {"enabled": False}}


def test_disabled_rejects(tmp_path, monkeypatch):
    monkeypatch.setattr(pp, "_get_project_dir", lambda: str(tmp_path))
    assert pp.register_original(OFF, "云纹", "李绣娘") is None
    assert pp.register_generated(OFF, "生成纹样") is None


def test_fingerprint_normalizes_whitespace():
    assert pp.fingerprint("云 纹 · 图案") == pp.fingerprint("云纹·图案")
    assert pp.fingerprint("云纹") != pp.fingerprint("水纹")


def test_register_and_trace_lineage(tmp_path, monkeypatch):
    monkeypatch.setattr(pp, "_get_project_dir", lambda: str(tmp_path))
    orig = pp.register_original(ON, "彝族云纹", "李绣娘", origin="楚雄", license="owned")
    gen = pp.register_generated(ON, "AI 生成云纹变体", parent_id=orig["id"])
    assert gen is not None and gen["kind"] == "generated"
    chain = pp.trace_lineage(gen["id"])
    roles = {c["role"] for c in chain}
    assert "self" in roles and "source" in roles
    cert = pp.export_certificate(gen["id"])
    assert cert["chain_length"] >= 2 and "生成即登记" in cert["note"]


def test_unlicensed_source_blocked_in_strict_mode(tmp_path, monkeypatch):
    monkeypatch.setattr(pp, "_get_project_dir", lambda: str(tmp_path))
    bad = pp.register_original(ON, "他人纹样", "未知", license="unlicensed")
    assert pp.register_generated(ON, "仿制生成", parent_id=bad["id"], strict_license=True) is None
    # 宽松模式可登记（仅作记录，不作商用授权）
    assert pp.register_generated(ON, "仿制生成", parent_id=bad["id"], strict_license=False) is not None


def test_missing_source_blocked_strict(tmp_path, monkeypatch):
    monkeypatch.setattr(pp, "_get_project_dir", lambda: str(tmp_path))
    assert pp.register_generated(ON, "凭空生成", parent_id="not_registered") is None


def test_list_and_snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr(pp, "_get_project_dir", lambda: str(tmp_path))
    a = pp.register_original(ON, "纹样A", "甲")
    b = pp.register_original(ON, "纹样B", "乙")
    pp.register_generated(ON, "生成A", parent_id=a["id"])
    assert len(pp.list_patterns("original")) == 2
    assert len(pp.list_patterns("generated")) == 1
    snap = pp.snapshot(ON)
    assert snap["enabled"] is True and snap["originals"] == 2 and snap["generated"] == 1


def test_original_idempotent(tmp_path, monkeypatch):
    monkeypatch.setattr(pp, "_get_project_dir", lambda: str(tmp_path))
    a = pp.register_original(ON, "同一纹样", "甲")
    b = pp.register_original(ON, "同一纹样", "甲")
    assert a["id"] == b["id"]
    assert len(pp.list_patterns("original")) == 1
