"""家庭 RAG 通用意图门回归测试（零 token、纯规则）。"""
import os

import pytest


def test_generic_intents_detected():
    from fuguoai_core.utils.family_rag import _is_generic_intent

    for q in (
        "武汉明天天气怎么样",
        "现在几点了",
        "手机电量还剩多少",
        "帮我订一张去北京的机票",
        "推荐一部科幻电影",
        "我要预约挂号",
        "附近有什么餐厅",
        "今天股票涨了吗",
    ):
        assert _is_generic_intent(q) is True, q


def test_family_subject_bypasses_gate():
    from fuguoai_core.utils.family_rag import _is_generic_intent

    for q in (
        "母亲的公司附近有什么交通设施",
        "爸爸今天去哪里了",
        "妹妹现在读几年级",
        "家里那只猫叫什么",
    ):
        assert _is_generic_intent(q) is False, q


def test_retrieve_blocks_generic_intent(tmp_path, monkeypatch):
    import fuguoai_core.utils.family_rag as fr

    monkeypatch.setattr(fr, "get_project_dir", lambda: str(tmp_path))
    store = fr.FamilyRAG({
        "FamilyRAG": {
            "enabled": True,
            "intent_gate": True,
            "embedding": {"type": "local"},
        }
    })
    assert store.add_fact("gate_probe", "哥哥在武汉工作", "family") is True
    assert store.retrieve("gate_probe", "武汉明天天气怎么样") == []
    assert os.path.exists(os.path.join(str(tmp_path), "data", "family_rag"))
