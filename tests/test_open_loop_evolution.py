"""承诺状态层的进化样本环（12-08）：只记不挡、零 token、不改召回/不驱动主动。"""
import tempfile

import fuguoai_core.utils.family_rag as fr
import fuguoai_core.utils.open_loop_events as ole


def _store(tmp_path, monkeypatch):
    monkeypatch.setattr(fr, "get_project_dir", lambda: str(tmp_path))
    monkeypatch.setattr(ole, "_get_project_dir", lambda: str(tmp_path))
    return fr.FamilyRAG({"FamilyRAG": {"enabled": True, "embedding": {"type": "local"}}})


def test_record_transition_privacy_and_overdue(tmp_path, monkeypatch):
    """事件只记哈希不记承诺原文；逾期按 due_at 判定；坏状态拒绝。"""
    monkeypatch.setattr(ole, "_get_project_dir", lambda: str(tmp_path))
    assert ole.record_transition("dev", "fid1", "答应带女儿去打疫苗", "open", due_at=100) is True
    rows = ole.read_events("dev")
    assert len(rows) == 1
    assert rows[0]["fact"] == ole._content_hash("答应带女儿去打疫苗", "fid1")
    assert "打疫苗" not in str(rows[0])
    assert rows[0]["overdue"] == 1  # due_at=100 已过
    assert ole.record_transition("dev", "fid1", "x", "garbage") is False


def test_snapshot_counts_and_completion(tmp_path, monkeypatch):
    """快照统计流转数/完成数/逾期数，完成率可核查。"""
    monkeypatch.setattr(ole, "_get_project_dir", lambda: str(tmp_path))
    ole.record_transition("dev", "a", "承诺A", "open", due_at=0)
    ole.record_transition("dev", "b", "承诺B", "done", created_at=100, due_at=0)
    ole.record_transition("dev", "c", "承诺C", "broken", due_at=100)
    s = ole.snapshot("dev")
    assert s["transitions"] == 3
    assert s["open"] == 1 and s["done"] == 1 and s["broken"] == 1
    assert s["completed"] == 2
    assert s["overdue"] == 1
    assert ole.snapshot("other_dev")["transitions"] == 0  # 设备隔离


def test_bad_line_ignored(tmp_path, monkeypatch):
    """事件流坏行跳过，不污染样本统计。"""
    monkeypatch.setattr(ole, "_get_project_dir", lambda: str(tmp_path))
    ole.record_transition("dev", "a", "承诺", "open")
    p = ole._events_path()
    with open(p, "a", encoding="utf-8") as f:
        f.write("NOT_JSON\n")
    assert ole.snapshot("dev")["transitions"] == 1


def test_add_and_update_emit_transition_events(tmp_path, monkeypatch):
    """登记 + 状态流转各记一条事件；哈希一致可串联同一承诺。"""
    store = _store(tmp_path, monkeypatch)
    f = store.add_open_loop("dev", "答应还书", object_name="图书馆")
    e1 = ole.read_events("dev")
    assert len(e1) == 1 and e1[0]["status"] == "open"

    store.update_open_loop("dev", f["id"], "done")
    e2 = ole.read_events("dev")
    assert len(e2) == 2
    assert e2[0]["status"] == "done" and e2[1]["status"] == "open"  # 倒序
    assert e2[0]["fact"] == e2[1]["fact"]  # 同一承诺哈希串联


def test_events_do_not_drive_recall_or_proactive(tmp_path, monkeypatch):
    """红线：事件存在也不改召回、不驱动 memory_timing_gate（0 流量期不改行为）。"""
    store = _store(tmp_path, monkeypatch)
    f = store.add_open_loop("dev", "答应下周三去打疫苗", due_at=1)
    store.update_open_loop("dev", f["id"], "done")
    # 召回仍隔离
    assert store.retrieve("dev", "打疫苗") == []
    # 时机门不因承诺到期而改变判定（未传 config → 默认关 → allow/1.0）
    from fuguoai_core.utils.memory_timing_gate import evaluate
    assert evaluate({}, "dev", "family_memory", "疫苗") == ("allow", 1.0)
    # 事件只记不挡：即使有样本，evaluate 也不读事件流
    assert ole.snapshot("dev")["transitions"] >= 2


def test_evolution_snapshot_wired(tmp_path, monkeypatch):
    """体检快照统计 open_loop_* 计数 + 承诺状态样本能力卡。"""
    store = _store(tmp_path, monkeypatch)
    store.add_open_loop("dev", "答应寄信")
    import fuguoai_core.api.self_evolution_routes as ser
    monkeypatch.setattr(ser, "get_config", lambda: {})
    snap = ser.build_snapshot("dev", {})
    assert snap["data"]["open_loop_transitions"] >= 1
    cards = {c["name"]: c for c in snap["capabilities"]}
    assert "承诺状态样本" in cards
    assert cards["承诺状态样本"]["on"] is True
    assert "10-20" in cards["承诺状态样本"].get("hint", "")  # 门槛明示，避免 ready 被误读为可驱动行为


def test_event_failure_never_blocks_transition(tmp_path, monkeypatch):
    """事件写失败（目录不可写）时，登记与状态流转仍成功（fail-soft）。"""
    store = _store(tmp_path, monkeypatch)

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(ole, "record_transition", boom)
    f = store.add_open_loop("dev", "答应浇花")
    assert f is not None
    d = store.update_open_loop("dev", f["id"], "done")
    assert d is not None and d["open_loop"]["status"] == "done"
