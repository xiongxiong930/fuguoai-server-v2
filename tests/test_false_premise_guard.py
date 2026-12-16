# -*- coding: utf-8 -*-
"""假前提拒答防御层回归：默认关、可回滚、fail-soft。"""
from fuguoai_core.utils import false_premise_guard as fpg


def test_default_off_returns_unchanged():
    p = "你是复果AI，一个陪伴玩具。"
    assert fpg.apply({}, p) == p
    assert fpg.apply(None, p) == p
    assert fpg.apply({"false_premise_guard": {}}, p) == p
    assert fpg.apply({"false_premise_guard": {"enabled": False}}, p) == p


def test_enabled_appends_and_preserves_original():
    cfg = {"false_premise_guard": {"enabled": True}}
    p = "你是复果AI，一个陪伴玩具。"
    out = fpg.apply(cfg, p)
    assert out.startswith(p)
    assert fpg._MARK in out
    assert "你是不是说过" in out
    assert "没有依据" in out


def test_idempotent_no_double_append():
    cfg = {"false_premise_guard": {"enabled": True}}
    once = fpg.apply(cfg, "基础提示词")
    twice = fpg.apply(cfg, once)
    assert once.count(fpg._MARK) == 1
    assert twice == once


def test_empty_prompt_not_touched():
    cfg = {"false_premise_guard": {"enabled": True}}
    assert fpg.apply(cfg, "") == ""
    assert fpg.apply(cfg, None) is None


def test_bad_config_fail_soft():
    p = "基础提示词"
    assert fpg.apply({"false_premise_guard": "not-a-dict"}, p) == p
    assert fpg.apply(["bad-type"], p) == p


def test_enabled_helper_default_false():
    assert fpg.enabled(None) is False
    assert fpg.enabled({}) is False
    assert fpg.enabled({"false_premise_guard": {"enabled": True}}) is True


def test_change_system_prompt_wiring():
    """接线闸门：回源活源码，确认假前提防御挂在 change_system_prompt 唯一收敛点。

    不导入 connection 模块——它顶层 auto_import 全插件，本地环境缺非核心依赖
    （markitdown/cnlunar），且批量跑测试时类对象可能被其他测试污染。改用 AST
    读活文件，纯静态、零依赖、零测试间污染，且直接验证"代码真的接上了"。
    """
    import ast
    import pathlib

    src_path = (
        pathlib.Path(__file__).resolve().parent.parent
        / "fuguoai_core" / "connection.py"
    )
    tree = ast.parse(src_path.read_text(encoding="utf-8"))

    cls = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.ClassDef) and n.name == "ConnectionHandler"
    )
    fn = next(
        n for n in cls.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        and n.name == "change_system_prompt"
    )
    seg = ast.get_source_segment(src_path.read_text(encoding="utf-8"), fn) or ""
    assert "false_premise_guard" in seg, "防御层未挂在 change_system_prompt"
    assert "apply" in seg
    assert "self.dialogue.update_system_message" in seg, "接线后未写回 dialogue"
