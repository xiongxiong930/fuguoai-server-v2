"""回忆录产线：口述→时间轴章节→书稿导出。默认关、不调 LLM。"""
import fuguoai_core.utils.memoir as m

ON = {"memoir": {"enabled": True}}
OFF = {"memoir": {"enabled": False}}


def test_disabled_rejects_writes(tmp_path, monkeypatch):
    monkeypatch.setattr(m, "_get_project_dir", lambda: str(tmp_path))
    assert m.add_fragment(OFF, "d1", "小时候的事") is None
    assert m.set_title(OFF, "d1", "我的回忆") is False


def test_stage_and_era_inference(tmp_path, monkeypatch):
    monkeypatch.setattr(m, "_get_project_dir", lambda: str(tmp_path))
    f = m.add_fragment(ON, "d1", "小时候在八十年代，我七八岁的时候天天爬山")
    assert f["stage"] == "童年"
    assert f["era"] == "八十年代"
    f2 = m.add_fragment(ON, "d1", "1998年我结婚了，爱人是老师")
    assert f2["stage"] == "成家" and f2["era"] == "1998年"


def test_explicit_stage_overrides_inference(tmp_path, monkeypatch):
    monkeypatch.setattr(m, "_get_project_dir", lambda: str(tmp_path))
    f = m.add_fragment(ON, "d1", "那时候的事", stage="晚年", era="2010年")
    assert f["stage"] == "晚年" and f["era"] == "2010年"


def test_build_chapters_groups_by_stage_in_life_order(tmp_path, monkeypatch):
    monkeypatch.setattr(m, "_get_project_dir", lambda: str(tmp_path))
    m.add_fragment(ON, "d1", "退休后每天去公园", speaker="爷爷")  # 晚年
    m.add_fragment(ON, "d1", "小时候爬树", speaker="爷爷")       # 童年
    m.add_fragment(ON, "d1", "年轻时当兵", speaker="爷爷")       # 青年
    chapters = m.build_chapters("d1")
    stages = [c["stage"] for c in chapters]
    assert stages == ["童年", "青年", "晚年"]  # 按人生阶段顺序，非录入顺序
    assert all(c["count"] == 1 for c in chapters)


def test_export_markdown_and_json(tmp_path, monkeypatch):
    monkeypatch.setattr(m, "_get_project_dir", lambda: str(tmp_path))
    m.set_title(ON, "d1", "爷爷的故事")
    m.add_fragment(ON, "d1", "小时候在乡下长大")
    md = m.export_manuscript("d1", "markdown")
    assert md["format"] == "markdown" and "爷爷的故事" in md["content"]
    assert "小时候在乡下长大" in md["content"]
    js = m.export_manuscript("d1", "json")
    assert js["title"] == "爷爷的故事" and len(js["chapters"]) == 1


def test_fragment_dedup_and_snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr(m, "_get_project_dir", lambda: str(tmp_path))
    m.add_fragment(ON, "d1", "同一句话重复录入")
    m.add_fragment(ON, "d1", "同一句话重复录入")
    assert len(m.list_fragments("d1")) == 1
    snap = m.snapshot(ON, "d1")
    assert snap["enabled"] is True and snap["fragments"] == 1 and snap["chapters"] == 1
