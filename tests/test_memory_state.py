"""记忆状态层单测（12-05/06/07 P1：沿边展开 + active 语义 + stale 传播，零 token）。"""
import json
import os
import sys
import tempfile
import threading

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fuguoai_core.utils import memory_state as ms


def _f(fid, content, **kw):
    d = {"id": fid, "content": content, "active": kw.pop("active", True)}
    d.update(kw)
    return d


def test_classify_active_three_semantics():
    facts = [
        _f("now", "现在喜欢海滩"),
        _f("old", "以前喜欢徒步", active=False),
        _f("pend", "待核候选", active=False, pending_correction=True),
        _f("susp", "关系终止挂起", active=False,
           suspend_reason="relationship_termination"),
        _f("weird", "未知 inactive", active=False),
    ]
    # 存储约定（family_rag.py:435）：败方 old.superseded_by = 胜方 now
    facts[1]["superseded_by"] = ["now"]
    superseded = ms._superseded_targets(facts)
    assert ms.classify_active(facts[0], superseded) == "current"
    assert ms.classify_active(facts[1], superseded) == "former"
    assert ms.classify_active(facts[2], superseded) == "hidden"
    assert ms.classify_active(facts[3], superseded) == "hidden"
    assert ms.classify_active(facts[4], superseded) == "hidden"


def test_classify_former_priority_when_superseded_and_reason():
    """显式撤回/挂起优先于 supersede——即使被指向也不能召回。"""
    f = _f("x", "x", active=False, suspend_reason="user_withdraw")
    assert ms.classify_active(f, {"x"}) == "hidden"


def test_expand_one_hop_both_edges():
    facts = [
        _f("now", "现在喜欢海滩"),
        _f("old", "以前喜欢徒步", active=False, superseded_by=["now"]),
        _f("conf", "对花粉过敏", conflict=True, conflict_with=["conf2"]),
        _f("conf2", "不对花粉过敏", conflict=True, conflict_with=["conf"]),
    ]
    out = ms.expand_one_hop(["now", "conf"], facts)
    by_id = {e["id"]: e for e in out}
    assert by_id["old"]["role"] == "former"
    assert by_id["old"]["via"] == "now"
    assert by_id["conf2"]["role"] == "conflict"
    assert by_id["conf2"]["via"] == "conf"


def test_expand_one_hop_skips_hidden():
    facts = [
        _f("now", "now"),
        _f("susp", "挂起", active=False, superseded_by=["now"],
           suspend_reason="relationship_termination"),
    ]
    out = ms.expand_one_hop(["now"], facts)
    by_id = {e["id"]: e for e in out}
    # 挂起条目即使被 supersede 也不能进展示（role=hidden 被过滤为 hidden，不在展示白名单）
    assert by_id["susp"]["role"] == "hidden"


def test_mark_stale_propagates_chain():
    facts = [
        _f("src", "源事实"),
        _f("d1", "派生结论1", derived_from=["src"]),
        _f("d2", "派生结论2", derived_from=["d1"]),
        _f("other", "无关", derived_from=["missing"]),
    ]
    # src 被 now 替代：src.superseded_by=[now]
    facts[0]["superseded_by"] = ["now"]
    st = ms.mark_stale(facts)
    assert "src" in st["stale_ids"]
    assert "d1" in st["stale_ids"]  # 一级传播
    assert "d2" in st["stale_ids"]  # 二级传播
    assert "other" not in st["stale_ids"]


def test_mark_stale_from_pending_correction():
    facts = [
        _f("p", "待核", active=False, pending_correction=True),
        _f("d", "基于待核的结论", derived_from=["p"]),
    ]
    st = ms.mark_stale(facts)
    assert "p" in st["stale_ids"] and "d" in st["stale_ids"]


def test_entries_for_display_hides_former_when_requested():
    facts = [
        _f("now", "现在"),
        _f("old", "以前", active=False, superseded_by=["now"]),
        _f("susp", "挂起", active=False, suspend_reason="relationship_termination"),
    ]
    ids = ["now"]
    all_entries = ms.entries_for_display(facts, ids, include_former=True)
    assert any(e["id"] == "old" and e["role"] == "former" for e in all_entries)
    assert all(e["id"] != "susp" for e in all_entries)

    conservative = ms.entries_for_display(facts, ids, include_former=False)
    assert all(e["role"] != "former" for e in conservative)


def test_snapshot_counts():
    facts = [
        _f("now", "now"),
        _f("old", "old", active=False, superseded_by=["now"]),
        _f("susp", "susp", active=False, suspend_reason="relationship_termination"),
        _f("d", "d", derived_from=["now"]),
    ]
    snap = ms.snapshot(facts)
    assert snap["counts"]["current"] == 2  # now + d
    assert snap["counts"]["former"] == 1
    assert snap["counts"]["hidden"] == 1
    # now.superseded_by=[old] 1 条 + d.derived_from=[now] 1 条 = 2
    assert snap["edges"] == 2


def test_fail_soft_on_malformed_input():
    assert ms.classify_active(None) == "hidden"
    assert ms.expand_one_hop([], [None, {}, "bad"]) == []
    assert ms.snapshot([])["total"] == 0
