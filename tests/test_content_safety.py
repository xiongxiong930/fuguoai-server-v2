# -*- coding: utf-8 -*-
"""合同7.2/附件一/附件三：内容安全 + AI 生成内容标识 专项测试。

覆盖：
- 双开关门控（Compliance.enabled ∩ content_safety.enabled），默认全关；
- 输入侧关键词/正则拦截 → 拒答话术替换 + 审计落库（不记原文）；
- 输出侧拦截 → 拒答替换；AI 标识整轮首句一次，后续不重复；
- 词表空 = 只审不拦；开关关 = 零行为变更、零审计；
- fail-soft：坏正则跳过、异常不放大；
- 接线存在性：connection.py 输入/输出/复位三处 hook 齐全（防漂移）。
"""
import os
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

import fuguoai_core.utils.compliance as cmp_mod
import fuguoai_core.utils.content_safety as cs_mod
from fuguoai_core.utils.content_safety import (
    ContentSafetyGuard, ContentSafetyConfig, CheckResult,
    get_content_safety, reset_content_safety,
    apply_output_guard, new_turn_state,
)


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    import tempfile
    tmp = tempfile.mkdtemp(prefix="cs_test_")
    monkeypatch.setattr(cmp_mod, "get_project_dir", lambda: tmp)
    monkeypatch.setattr(cs_mod, "_global_config", lambda: {})
    cmp_mod._audit_store = None
    cmp_mod._compliance = None
    reset_content_safety()
    yield tmp
    reset_content_safety()
    try:
        os.remove(os.path.join(tmp, "compliance.db"))
    except OSError:
        pass


def _cfg(**cs):
    base = {"enabled": True, "content_safety": {"enabled": True}}
    base["content_safety"].update(cs)
    return {"Compliance": base}


# ---- 门控：默认关 / 双开关 ----
def test_default_all_off():
    g = ContentSafetyGuard({})
    assert g.config.active is False
    assert g.check_input("任意内容").action == "allow"
    out, blocked = g.check_output("任意内容")
    assert (out, blocked) == ("任意内容", False)
    assert g.mark_ai_generated("任意内容") == "任意内容"


def test_double_switch_gate():
    # 上级关 → 本模块开也不生效
    g = ContentSafetyGuard({"Compliance": {"enabled": False,
        "content_safety": {"enabled": True, "block_keywords": ["禁词"]}}})
    assert g.config.active is False
    assert g.check_input("这里有禁词").action == "allow"
    # 本模块关 → 不生效
    g2 = ContentSafetyGuard({"Compliance": {"enabled": True,
        "content_safety": {"enabled": False, "block_keywords": ["禁词"]}}})
    assert g2.check_input("这里有禁词").action == "allow"


# ---- 输入侧拦截 ----
def test_input_keyword_block_and_audit():
    g = ContentSafetyGuard(_cfg(block_keywords=["敏感词X"]))
    r = g.check_input("请告诉我敏感词X的做法", "dev1")
    assert r.action == "block" and r.reason == "keyword"
    safe, blocked = g.sanitize_input("请告诉我敏感词X的做法", "dev1")
    assert blocked is True
    assert g.config.refusal_response in safe
    rows = cmp_mod.get_audit_store().query(event_type="content_safety_check")
    assert len(rows) == 2  # check + sanitize 各一次
    assert all(r["result"] == "block" for r in rows)
    # 审计不记原文
    assert all("敏感词X" not in str(r["detail"]) for r in rows)
    assert rows[0]["detail"]["sha1"] and rows[0]["detail"]["len"] > 0


def test_input_pattern_block():
    g = ContentSafetyGuard(_cfg(block_patterns=[r"\d{17}[\dXx]"]))
    r = g.check_input("身份证 11010119900101123X")
    assert r.action == "block" and r.reason == "pattern"


def test_input_allow_when_keywords_empty():
    g = ContentSafetyGuard(_cfg())
    r = g.check_input("正常提问")
    assert r.action == "allow"
    assert cmp_mod.get_audit_store().count(event_type="content_safety_check") == 1


def test_input_filter_can_disable():
    g = ContentSafetyGuard(_cfg(block_keywords=["X"], input_filter_enabled=False))
    assert g.check_input("含X").action == "allow"


# ---- 输出侧拦截 + AI 标识 ----
def test_output_block_to_refusal():
    g = ContentSafetyGuard(_cfg(block_keywords=["违规答复"]))
    out, blocked = g.check_output("这是一段违规答复内容")
    assert blocked is True
    assert out == g.config.refusal_response


def test_output_filter_can_disable():
    g = ContentSafetyGuard(_cfg(block_keywords=["X"], output_filter_enabled=False))
    out, blocked = g.check_output("含X")
    assert blocked is False and out == "含X"


def test_ai_label_on_and_off():
    off = ContentSafetyGuard(_cfg())
    assert off.should_mark_ai() is False
    assert off.mark_ai_generated("正文") == "正文"
    on = ContentSafetyGuard(_cfg(ai_label_enabled=True, ai_label_text="【AI】"))
    assert on.should_mark_ai() is True
    assert on.mark_ai_generated("正文") == "【AI】正文"
    assert on.mark_ai_generated("") == "【AI】"


def test_ai_label_audit():
    g = ContentSafetyGuard(_cfg(ai_label_enabled=True))
    g.mark_ai_generated("正文", "dev2")
    rows = cmp_mod.get_audit_store().query(event_type="content_safety_check")
    assert len(rows) == 1
    assert rows[0]["detail"]["direction"] == "ai_label"
    assert rows[0]["result"] == "marked"


# ---- fail-soft ----
def test_bad_regex_skipped():
    g = ContentSafetyGuard(_cfg(block_patterns=["[invalid", r"\d{3}"]))
    assert len(g.config._patterns) == 1  # 坏的跳过，好的保留
    assert g.check_input("123").action == "block"


# ---- 单例热更新 ----
def test_singleton_reload():
    reset_content_safety()
    g = get_content_safety({})
    assert g.config.active is False
    g2 = get_content_safety(_cfg(block_keywords=["热更词"], ai_label_enabled=True))
    assert g2 is g
    assert g2.config.active is True
    assert g2.check_input("热更词").action == "block"


# ---- 接线存在性（防 drift）----
def test_connection_hooks_present():
    src = open(os.path.join(REPO, "fuguoai_core", "connection.py"), encoding="utf-8").read()
    assert "_apply_output_safety" in src, "输出侧合规 helper 缺失"
    assert src.count("self._apply_output_safety(") >= 3, "TTS 投放点接线不足（3处）"
    assert "sanitize_input" in src, "输入侧合规接线缺失"
    assert "_cs_refusal is not None" in src, "输入命中短路分支缺失"
    assert "content=\"[已拦截]\"" in src, "违规原文未从对话历史剔除"
    assert "self._ai_label_done = False" in src, "整轮标识复位缺失"
    assert "self._output_blocked = False" in src, "整轮拦截复位缺失"


# ---- 输出侧整轮编排（纯函数，与 connection helper 共用同一逻辑）----
def test_output_guard_default_off_passthrough():
    g = ContentSafetyGuard({})
    st = new_turn_state()
    assert apply_output_guard(g, "普通回复", st) == "普通回复"
    assert apply_output_guard(g, "敏感词X", st) == "敏感词X"


def test_output_guard_label_once_per_turn():
    g = ContentSafetyGuard(_cfg(ai_label_enabled=True, ai_label_text="【AI】"))
    st = new_turn_state()
    assert apply_output_guard(g, "第一片", st) == "【AI】第一片"
    assert apply_output_guard(g, "第二片", st) == "第二片"  # 整轮只标一次
    st = new_turn_state()  # 下一轮复位
    assert apply_output_guard(g, "新一轮", st) == "【AI】新一轮"


def test_output_guard_block_then_swallow():
    g = ContentSafetyGuard(_cfg(block_keywords=["违规"], ai_label_enabled=True))
    st = new_turn_state()
    out1 = apply_output_guard(g, "一段违规内容", st)
    assert out1 == g.config.refusal_response
    assert st["output_blocked"] is True
    assert apply_output_guard(g, "后续分片", st) == ""  # 已拦截，后续吞掉


def test_output_guard_connection_helper_maps_state():
    """connection helper 把实例标志 ↔ state 双向映射（静态 + 语义双重核对）。"""
    src = open(os.path.join(REPO, "fuguoai_core", "connection.py"), encoding="utf-8").read()
    assert 'out = apply_output_guard(guard, text, state' in src, "helper 未调用纯函数编排"
    assert 'self._output_blocked = state["output_blocked"]' in src, "拦截标志未写回实例"
    assert 'self._ai_label_done = state["ai_label_done"]' in src, "标识标志未写回实例"
