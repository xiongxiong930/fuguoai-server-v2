"""检索证据尺子（对标 12-01/12-06：假前提拒答 / 撤回即拒 / 事实更正后旧结论失效）。

定位：**离线尺子，不改召回排序**。0 真实流量期只固化"该召回什么、不该召回什么"的
期望行为，作为未来动阈值/改召回前的回归基线；xfail 项是已实测的当前短板，明示
而非掩盖。跑法：python3 -m pytest tests/test_retrieval_evidence_rubric.py -q

口径（来自 12-06 LongMemOS一手：LoCoMo Cat1-4 92.86% vs Cat5 对抗拒答 65.02%，
多跳冲突 CR-MH 仅 10%；均为作者自报+自建基准，分数不采信，只抄"尺子分类"方法）：
  - 假前提拒答（Cat5 类）：问句预设了不存在的事实 → 不该拿相似但无关的事实回答；
  - 撤回即拒：用户撤回/擦除的事实 → 永不召回；
  - 更正失效：源事实被 supersede → 基于它的派生结论必须标 stale、不进展示层。
"""
import os
import sys
import threading

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fuguoai_core.utils import family_rag as fr
from fuguoai_core.utils import memory_state as ms


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(fr, "get_project_dir", lambda: str(tmp_path))
    s = fr.FamilyRAG.__new__(fr.FamilyRAG)
    for k, v in dict(
        enabled=True, top_k=5, min_score=0.0, rel_gap=0.0, intent_gate=True,
        decay_enabled=False, provenance_enabled=True, conflict_detect=False,
        _dir=os.path.join(str(tmp_path), "data", "family_rag"), _mem={},
        _io_lock=threading.RLock(), _migrate_lock=threading.Lock(),
        _migrate_ts={}, _emb_type="test", _test_llm=None,
    ).items():
        setattr(s, k, v)

    class _Emb:
        type_key = "test"

        def embed(self, texts):
            out = []
            for t in texts:
                t = str(t)
                if "女儿" in t or "读书" in t:
                    out.append([1.0, 0.0, 0.0])
                elif "火星" in t:
                    out.append([0.9, 0.1, 0.0])
                elif "花粉" in t or "过敏" in t:
                    out.append([0.0, 0.0, 1.0])
                else:
                    out.append([0.0, 1.0, 0.0])
            return out

    s.embedding = _Emb()
    did = "rubricdev"  # 须为 normalize_device_id 后的形态，否则 register/快照读写错 key
    s._mem[did] = {"facts": [
        {"id": "f1", "content": "女儿在读书", "active": True,
         "vec": [1.0, 0.0, 0.0], "emb_type": "test", "ts": 100},
        {"id": "f2", "content": "爸爸对花粉过敏", "active": True,
         "vec": [0.0, 0.0, 1.0], "emb_type": "test", "ts": 100},
    ]}
    s._save(did, s._mem[did])
    return s, did


# ── 已具备能力：作为回归基线锁定 ──────────────────────────────

def test_generic_intent_no_recall(store):
    """通用任务问句（天气/时间/设备）不召回家庭事实——意图门已实现。"""
    s, did = store
    assert s.retrieve(did, "今天天气怎么样") == []
    assert s.retrieve(did, "蓝牙连不上怎么重启") == []


def test_family_subject_bypasses_generic_gate(store):
    """带家庭成员词时不能被通用门误杀（'妈妈的公司附近交通'合法）。"""
    from fuguoai_core.utils.family_rag import _is_generic_intent
    assert _is_generic_intent("妈妈的公司附近有什么交通设施") is False
    assert _is_generic_intent("附近的天气") is True


def test_withdraw_physical_delete_never_recalled(store):
    """撤回=remove_fact 物理删除，库里无 → 永不召回。"""
    s, did = store
    assert s.remove_fact(did, "f1") is True
    assert all("女儿" not in x for x in s.retrieve(did, "女儿"))


def test_relationship_suspend_never_recalled(store):
    """关系终止软挂起（suspend_reason）→ active=False → 永不召回。"""
    s, did = store
    assert s.suspend_all(did, "rubric") == 2
    assert s.retrieve(did, "女儿") == []
    assert s.retrieve(did, "花粉") == []


def test_pending_correction_never_recalled(store):
    """待核纠错候选（pending_correction）→ active=False → 永不召回。"""
    s, did = store
    with s._io_lock:
        s._mem[did]["facts"][0]["active"] = False
        s._mem[did]["facts"][0]["pending_correction"] = True
        snap = __import__("copy").deepcopy(s._mem[did])
    s._save(did, snap)
    assert s.retrieve(did, "女儿") == []


def test_supersede_old_fact_becomes_former_not_current(store):
    """override/supersede 后旧事实是 former（历史），不再是 current。"""
    s, did = store
    with s._io_lock:
        f1 = s._mem[did]["facts"][0]
        f1["active"] = False
        f1["superseded_by"] = "f-new"       # 败方记胜方 id（family_rag.py:435）
        s._mem[did]["facts"].append({
            "id": "f-new", "content": "女儿在上大学", "active": True,
            "vec": [1.0, 0.0, 0.0], "emb_type": "test", "ts": 200,
        })
        snap = __import__("copy").deepcopy(s._mem[did])
    s._save(did, snap)
    all_facts = s._get_mem(did)["facts"]
    snap_state = ms.snapshot(all_facts)
    assert snap_state["counts"]["current"] >= 1
    assert snap_state["counts"]["former"] == 1


def test_correction_invalidates_derived_conclusion(store):
    """事实更正后，基于它的派生结论必须 stale（不进展示层）——#289 核心。"""
    s, did = store
    assert s.register_derived_from(did, "f2", ["f1"]) is True
    s._mem[did]["facts"][0]["active"] = False
    s._mem[did]["facts"][0]["superseded_by"] = "f2"  # f1 被 f2 替代
    s._save(did, __import__("copy").deepcopy(s._mem[did]))
    st = s.memory_state_snapshot(did)
    assert st["stale"] >= 1


# ── 已知短板：xfail 明示，绝不写假通过 ────────────────────────

@pytest.mark.xfail(
    reason="实测短板（2026-12-07）：假前提问句'女儿的火星基地'会误召回'女儿在读书'。"
           "意图门只挡通用任务词，无前提存在性校验。对标 Cat5 对抗拒答行业未解（65%），"
           "0 数据期不改召回；待真机样本或独立拒答门落地后转正。",
    strict=False,
)
def test_false_premise_should_refuse(store):
    """假前提：问句预设不存在的'火星基地'，不该拿相似家庭事实回答。"""
    s, did = store
    got = s.retrieve(did, "女儿的火星基地怎么样了")
    assert got == [], f"假前提被误召回：{got}"
