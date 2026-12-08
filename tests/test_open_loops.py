"""未兑现承诺 / 待办状态层（12-08，open_loops）：零 token、不进召回、可核查。

红线：承诺条目 active=False → retrieve 天然隔离；不改 retrieve 一字；
状态流转绝不把承诺放回召回；擦除/清空仍覆盖承诺条目。
"""
import json

import fuguoai_core.utils.family_rag as fr


def _store(tmp_path, monkeypatch):
    monkeypatch.setattr(fr, "get_project_dir", lambda: str(tmp_path))
    return fr.FamilyRAG({"FamilyRAG": {"enabled": True, "embedding": {"type": "local"}}})


# ── 状态层核心 ──────────────────────────────────────────────
def test_add_open_loop_isolate_from_recall(tmp_path, monkeypatch):
    """承诺登记后绝不进 retrieve（active=False 隔离），但列表可见。"""
    store = _store(tmp_path, monkeypatch)
    f = store.add_open_loop(
        "loop_dev", "答应周末带女儿去公园",
        object_name="女儿", due_at=1765000000, source_turn_id="t_promise",
    )
    assert f is not None
    assert f["category"] == "commitment"
    assert f["active"] is False
    assert f["open_loop"]["status"] == "open"
    assert f["open_loop"]["object"] == "女儿"
    assert f["open_loop"]["due_at"] == 1765000000
    assert f["source_turn_id"] == "t_promise"
    # 关键红线：任何问句都不召回承诺
    assert store.retrieve("loop_dev", "周末去公园") == []
    assert store.retrieve("loop_dev", "女儿") == []
    assert len(store.list_open_loops("loop_dev")) == 1


def test_open_loop_never_leaks_into_structured_display(tmp_path, monkeypatch):
    """承诺是 hidden，不进 retrieve_structured 的展示条目。"""
    store = _store(tmp_path, monkeypatch)
    store.add_open_loop("loop_dev", "答应帮妈妈取药")
    shown = store.retrieve_structured("loop_dev", "取药")
    assert shown == []


def test_status_transition_done_broken_reopen(tmp_path, monkeypatch):
    """状态机 open→done→open→broken：revision 递增、closed_at 正确、始终 active=False。"""
    store = _store(tmp_path, monkeypatch)
    f = store.add_open_loop("loop_dev", "答应明天交报告")
    fid = f["id"]
    assert f["revision"] == 1

    done = store.update_open_loop("loop_dev", fid, "done")
    assert done["open_loop"]["status"] == "done"
    assert done["open_loop"]["closed_at"] > 0
    assert done["revision"] == 2
    assert done["active"] is False

    reopen = store.update_open_loop("loop_dev", fid, "open")
    assert reopen["open_loop"]["status"] == "open"
    assert reopen["open_loop"]["closed_at"] == 0
    assert reopen["revision"] == 3

    broken = store.update_open_loop("loop_dev", fid, "broken")
    assert broken["open_loop"]["status"] == "broken"
    assert broken["open_loop"]["closed_at"] > 0
    # 全程不召回
    assert store.retrieve("loop_dev", "交报告") == []


def test_status_filter_and_summary(tmp_path, monkeypatch):
    """按状态筛选；list_open_loops 支持 open/done/broken 过滤。"""
    store = _store(tmp_path, monkeypatch)
    a = store.add_open_loop("loop_dev", "答应买牛奶")
    b = store.add_open_loop("loop_dev", "答应修灯泡")
    store.update_open_loop("loop_dev", a["id"], "done")
    assert len(store.list_open_loops("loop_dev", "open")) == 1
    assert len(store.list_open_loops("loop_dev", "done")) == 1
    assert len(store.list_open_loops("loop_dev", "broken")) == 0
    assert b["id"] == store.list_open_loops("loop_dev", "open")[0]["id"]


def test_invalid_status_rejected(tmp_path, monkeypatch):
    """非法状态与不存在的 fact_id 拒绝，不产生写入。"""
    store = _store(tmp_path, monkeypatch)
    f = store.add_open_loop("loop_dev", "答应浇花")
    assert store.update_open_loop("loop_dev", f["id"], "garbage") is None
    assert store.update_open_loop("loop_dev", "not_exist", "done") is None
    assert store.list_open_loops("loop_dev")[0]["open_loop"]["status"] == "open"


def test_restore_all_does_not_reactivate_commitments(tmp_path, monkeypatch):
    """关系终止恢复只认 suspend_reason，绝不把承诺 active 置回 True。"""
    store = _store(tmp_path, monkeypatch)
    f = store.add_open_loop("loop_dev", "答应寄明信片")
    # 模拟关系终止挂起：suspend_all 只动 active=True 的条目
    assert store.suspend_all("loop_dev") == 0
    assert store.restore_all("loop_dev") == 0
    now = store.list_open_loops("loop_dev")[0]
    assert now["active"] is False
    assert store.retrieve("loop_dev", "明信片") == []


def test_duplicate_content_does_not_reopen_done(tmp_path, monkeypatch):
    """同内容重复登记：刷新到期，但不重开已完成状态、revision 不倒退。"""
    store = _store(tmp_path, monkeypatch)
    f = store.add_open_loop("loop_dev", "答应打电话给爷爷", due_at=100)
    store.update_open_loop("loop_dev", f["id"], "done")
    dup = store.add_open_loop("loop_dev", "答应打电话给爷爷", due_at=200)
    assert dup["id"] == f["id"]
    assert dup["open_loop"]["status"] == "done"
    assert dup["open_loop"]["due_at"] == 200
    assert len(store.list_open_loops("loop_dev")) == 1


def test_clear_removes_commitments(tmp_path, monkeypatch):
    """清空家庭记忆时承诺一并清除（擦除半径覆盖 active=False 条目）。"""
    store = _store(tmp_path, monkeypatch)
    store.add_open_loop("loop_dev", "答应还书")
    assert len(store.list_open_loops("loop_dev")) == 1
    store.clear("loop_dev")
    assert store.list_open_loops("loop_dev") == []
    assert store.retrieve("loop_dev", "还书") == []


def test_commitment_export_contains_open_loop(tmp_path, monkeypatch):
    """导出承诺条目带 open_loop 完整状态（用户可见可勾选）。"""
    store = _store(tmp_path, monkeypatch)
    f = store.add_open_loop("loop_dev", "答应捐款", object_name="红十字")
    clean = store._clean_fact(store._get_mem("loop_dev")["facts"][0])
    assert clean["id"] == f["id"]
    assert clean["open_loop"]["object"] == "红十字"
    assert clean["open_loop"]["status"] == "open"
    assert "vec" not in clean


def test_legacy_fact_open_loop_defaults_empty(tmp_path, monkeypatch):
    """普通事实对外 open_loop 为空 dict，向后兼容。"""
    store = _store(tmp_path, monkeypatch)
    clean = store._clean_fact({"id": "legacy", "content": "旧事实"})
    assert clean["open_loop"] == {}
    assert clean["category"] == "other"


class _FakeLLM:
    def response_no_stream(self, system_prompt, user_prompt):
        yield json.dumps([{"content": "女儿喜欢画画", "category": "family"}], ensure_ascii=False)


def test_auto_extract_never_creates_commitments(tmp_path, monkeypatch):
    """对话自动抽取只产出普通事实，不会误生承诺（承诺只能显式登记）。"""
    store = _store(tmp_path, monkeypatch)
    store._set_test_llm(_FakeLLM())
    store.extract_and_store("loop_dev", "q", "a", {})
    assert store.list_open_loops("loop_dev") == []
    assert len(store.list_facts("loop_dev")) == 1
    assert store.list_facts("loop_dev")[0]["active"] is True
