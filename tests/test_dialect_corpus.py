"""方言标本库：采集规范 + 发音人授权链 + 离线词表（默认关、撤权即剔除）。"""
import fuguoai_core.utils.dialect_corpus as dc

ON = {"dialect_corpus": {"enabled": True}}
OFF = {"dialect_corpus": {"enabled": False}}


def test_disabled_rejects_writes(tmp_path, monkeypatch):
    monkeypatch.setattr(dc, "_get_project_dir", lambda: str(tmp_path))
    assert dc.grant_speaker(OFF, "武汉", "s1", "张三") is False
    assert dc.add_entry(OFF, "武汉", "吃了冇", "s1") is None


def test_grant_add_list(tmp_path, monkeypatch):
    monkeypatch.setattr(dc, "_get_project_dir", lambda: str(tmp_path))
    assert dc.grant_speaker(ON, "武汉", "s1", "张三") is True
    e = dc.add_entry(ON, "武汉", "吃了冇", "s1", "audio/wh001.wav")
    assert e is not None and e["speaker_id"] == "s1"
    assert len(dc.list_entries("武汉")) == 1
    assert dc.list_speakers("武汉")[0]["consent"] == "granted"


def test_unauthorized_speaker_cannot_add(tmp_path, monkeypatch):
    monkeypatch.setattr(dc, "_get_project_dir", lambda: str(tmp_path))
    assert dc.add_entry(ON, "武汉", "吃了冇", "unknown") is None
    assert dc.list_entries("武汉") == []


def test_revoke_removes_from_offline_lexicon_but_keeps_entry(tmp_path, monkeypatch):
    monkeypatch.setattr(dc, "_get_project_dir", lambda: str(tmp_path))
    dc.grant_speaker(ON, "武汉", "s1", "张三")
    dc.grant_speaker(ON, "武汉", "s2", "李四")
    dc.add_entry(ON, "武汉", "吃了冇", "s1")
    dc.add_entry(ON, "武汉", "喝么事", "s2")
    assert dc.export_offline_lexicon("武汉")["count"] == 2

    dc.revoke_speaker(ON, "武汉", "s1")
    lex = dc.export_offline_lexicon("武汉")
    assert lex["count"] == 1 and "吃了冇" not in lex["phrases"]
    # 原文保留（不删数据），只是不进离线词表
    assert len(dc.list_entries("武汉")) == 2
    # 撤权后该发音人不能再新增语料
    assert dc.add_entry(ON, "武汉", "新的一句", "s1") is None


def test_regrant_restores_lexicon(tmp_path, monkeypatch):
    monkeypatch.setattr(dc, "_get_project_dir", lambda: str(tmp_path))
    dc.grant_speaker(ON, "武汉", "s1", "张三")
    dc.add_entry(ON, "武汉", "吃了冇", "s1")
    dc.revoke_speaker(ON, "武汉", "s1")
    assert dc.export_offline_lexicon("武汉")["count"] == 0
    dc.grant_speaker(ON, "武汉", "s1", "张三")
    assert dc.export_offline_lexicon("武汉")["count"] == 1


def test_collection_spec_is_deliverable():
    s = dc.COLLECTION_SPEC
    assert s["sample_rate_hz"] == 16000
    assert "speaker_id" in s["speaker_required_fields"]
    assert "consent" in s["speaker_required_fields"]
    assert "撤权" in s["privacy"]


def test_snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr(dc, "_get_project_dir", lambda: str(tmp_path))
    dc.grant_speaker(ON, "武汉", "s1", "张三")
    dc.add_entry(ON, "武汉", "吃了冇", "s1")
    snap = dc.snapshot(ON, "武汉")
    assert snap["enabled"] is True
    assert snap["entries"] == 1 and snap["granted_speakers"] == 1
    assert snap["offline_lexicon_count"] == 1
