# -*- coding: utf-8 -*-
"""自然语言记忆控制指令层回归（2026-12-15，卡位 C 子项）。

守住三件事：
1. 三类口语意图（skip/withhold/forget）纯规则识别正确，长词优先；
2. 默认关闭 —— 未显式 enabled=true 时 record() 零产出（守先别固）；
3. 只识别不执行 —— record() 不碰 family_rag 数据，异常全吞。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from fuguoai_core.utils import memory_control as mc


class TestDetect:
    def test_skip_intents(self):
        for q in ("别记", "别记这个", "不要记了", "不用记这条", "别存这个", "别记住"):
            r = mc.detect(q)
            assert r and r["action"] == "skip", (q, r)

    def test_withhold_intents(self):
        for q in ("暂时别提", "先别提这个", "暂时不要提爸爸的事", "暂时别说", "先别说这个"):
            r = mc.detect(q)
            assert r and r["action"] == "withhold", (q, r)

    def test_forget_intents(self):
        for q in ("忘掉", "忘掉爸爸的事", "忘了这件事", "删除关于花粉的", "删掉关于爸爸的"):
            r = mc.detect(q)
            assert r and r["action"] == "forget", (q, r)

    def test_longest_keyword_wins(self):
        # "暂时别提" 必须优先于 "别记"，不能把 withhold 误判成 forget/skip
        assert mc.detect("暂时别提这件事")["action"] == "withhold"
        # "别记了" 是 cancel 本轮写入（skip），长词优先于 "别记"
        assert mc.detect("别记了这件事")["action"] == "skip"
        # 明确的"忘掉"才是 forget（针对已存内容）
        assert mc.detect("忘掉这件事")["action"] == "forget"

    def test_target_extracted(self):
        assert mc.detect("别记爸爸的生日")["target"] == "爸爸的生日"
        assert mc.detect("忘掉花粉过敏")["target"] == "花粉过敏"

    def test_no_match_and_empty(self):
        for q in (None, "", "你好", "讲个故事", "不对", "谢谢"):
            assert mc.detect(q) is None, q


class TestGateAndSafety:
    def test_default_off(self):
        assert mc.enabled(None) is False
        assert mc.enabled({}) is False
        assert mc.enabled({"memory_control": {}}) is False
        assert mc.enabled({"memory_control": {"enabled": False}}) is False
        # 默认关时 record 零产出
        assert mc.record({}, "d1", "别记这个") is None
        assert mc.record({"memory_control": {"enabled": False}}, "d1", "忘掉") is None

    def test_record_when_enabled_only_records(self):
        cfg = {"memory_control": {"enabled": True}}
        before = len(mc.recent("d1"))
        r = mc.record(cfg, "d1", "暂时别提爸爸的事")
        assert r == {"action": "withhold", "target": "爸爸的事"}
        after = mc.recent("d1")
        assert len(after) == before + 1
        assert after[-1]["action"] == "withhold"
        assert after[-1]["device_id"] == "d1"
        # 关键：意图里不含"删"的执行标记，本层只识别
        assert "executed" not in after[-1]

    def test_no_family_rag_side_effect(self):
        """record 不得调用 family_rag 任何写接口（用 sys.modules 下套拦截）。"""
        cfg = {"memory_control": {"enabled": True}}
        import fuguoai_core.utils.family_rag as fr
        original = {n: getattr(fr.FamilyRAG, n, None)
                    for n in ("remove_fact", "suspend_all", "add_fact", "upsert_fact")}
        called = []
        for n in original:
            if original[n] is not None:
                setattr(fr.FamilyRAG, n,
                        lambda self, *a, _n=n, **k: called.append(_n))
        try:
            mc.record(cfg, "d2", "忘掉爸爸的事")
            assert called == [], f"record 触发了记忆写接口: {called}"
        finally:
            for n, fn in original.items():
                if fn is not None:
                    setattr(fr.FamilyRAG, n, fn)

    def test_recent_filter_by_device(self):
        cfg = {"memory_control": {"enabled": True}}
        mc.record(cfg, "filter_dev_a", "别记A")
        mc.record(cfg, "filter_dev_b", "别记B")
        a = mc.recent("filter_dev_a")
        assert a and all(r["device_id"] == "filter_dev_a" for r in a)
