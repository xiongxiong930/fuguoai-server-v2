"""家庭矛盾自检测 / 自动消解 / 人工处置 —— 纯本地确定性功能测试（零 token）。

不依赖 bge/fastembed：注入 FakeEmbedding 控制余弦相似度，使矛盾判定可重现。
覆盖：
  T1 检测触发（R1 高相似+单边否定）
  T2 auto=off    只标记不仲裁（resolved=False）
  T3 auto=keep_both 双活 + 双方标 resolved（保留 conflict=True）
  T4 auto=override  新事实为胜方，对端软淘汰(active=False + superseded_by)
  T5 人工 resolve_conflict(override)：指定胜方，对端软淘汰
  T6 get_conflicts 去重双向对分组
  T7 自动消解保留 conflict=True 维持可观测性
"""

import os
import sys
import tempfile
import shutil

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fuguoai_core.utils.family_rag import FamilyRAG


class FakeEmbedding:
    type_key = "fake"

    def embed(self, texts):
        out = []
        for t in texts:
            v = [0.0] * 16
            if "对花粉过敏" in t:
                v[0] = 1.0
            elif "钓鱼" in t:
                v[0] = 0.0
                v[1] = 1.0
            else:
                v[2] = 1.0
            # 否定词变体：在基向量上叠加极小扰动，使余弦≈0.995（仍 >=dup_sim 0.78）
            if "不" in t:
                v[3] = 0.1
            out.append(v)
        return out


def make_rag(auto="off"):
    cfg = {
        "FamilyRAG": {
            "enabled": True,
            "conflict_detect": True,
            "conflict_sim": 0.55,
            "conflict_dup_sim": 0.78,
            "conflict_auto_resolve": auto,
            "embedding": {"type": "fake"},
        }
    }
    fr = FamilyRAG(cfg)
    fr.embedding = FakeEmbedding()
    fr._dir = tempfile.mkdtemp(prefix="famrag_test_")
    return fr


def fid(fr, content):
    import hashlib
    return hashlib.sha1(content.encode("utf-8")).hexdigest()[:16]


def cleanup(fr):
    shutil.rmtree(fr._dir, ignore_errors=True)


FACT_A = "爸爸对花粉过敏"
FACT_B = "爸爸不对花粉过敏"
FACT_UNREL = "爷爷喜欢钓鱼"


def test_detect_fires():
    fr = make_rag("off")
    try:
        fr.upsert_fact("dev1", FACT_A)
        fa = fr.upsert_fact("dev1", FACT_B)
        assert fa is not None
        data = fr._get_mem("dev1")
        facts = {f["id"]: f for f in data["facts"]}
        assert facts[fid(fr, FACT_A)]["conflict"] is True
        assert facts[fid(fr, FACT_B)]["conflict"] is True
        assert fid(fr, FACT_A) in facts[fid(fr, FACT_B)]["conflict_with"]
    finally:
        cleanup(fr)


def test_auto_off_no_resolve():
    fr = make_rag("off")
    try:
        fr.upsert_fact("dev1", FACT_A)
        fr.upsert_fact("dev1", FACT_B)
        data = fr._get_mem("dev1")
        for f in data["facts"]:
            # 未冲突事实不落 resolved 键，读取以默认值 False 为准（_clean_fact/retrieve 均 .get 兜底）
            assert f.get("resolved", False) is False, f
    finally:
        cleanup(fr)


def test_auto_keep_both():
    fr = make_rag("keep_both")
    try:
        fr.upsert_fact("dev1", FACT_A)
        fr.upsert_fact("dev1", FACT_B)
        data = fr._get_mem("dev1")
        facts = {f["id"]: f for f in data["facts"]}
        a, b = facts[fid(fr, FACT_A)], facts[fid(fr, FACT_B)]
        assert a.get("resolved") and b.get("resolved")
        assert a.get("resolution") == "auto_keep_both" and b.get("resolution") == "auto_keep_both"
        assert a.get("active", True) is True and b.get("active", True) is True
        assert a.get("conflict") is True and b.get("conflict") is True  # 保留可观测
    finally:
        cleanup(fr)


def test_auto_override():
    fr = make_rag("override")
    try:
        fr.upsert_fact("dev1", FACT_A)        # 先入 A
        fb = fr.upsert_fact("dev1", FACT_B)   # 后入 B = 胜方
        assert fb is not None
        data = fr._get_mem("dev1")
        facts = {f["id"]: f for f in data["facts"]}
        a, b = facts[fid(fr, FACT_A)], facts[fid(fr, FACT_B)]
        assert b.get("active", True) is True            # 新事实胜方活
        assert a.get("active", True) is False           # 对端软淘汰
        assert a.get("superseded_by") == fid(fr, FACT_B)
        assert a.get("resolution") == "auto_override"
        assert a.get("conflict") is True                # 保留可观测
    finally:
        cleanup(fr)


def test_manual_resolve_override():
    fr = make_rag("off")
    try:
        fr.upsert_fact("dev1", FACT_A)
        fr.upsert_fact("dev1", FACT_B)
        # 指定 A 为胜方
        ok = fr.resolve_conflict("dev1", fid(fr, FACT_A), "override", "human")
        assert ok is True
        data = fr._get_mem("dev1")
        facts = {f["id"]: f for f in data["facts"]}
        a, b = facts[fid(fr, FACT_A)], facts[fid(fr, FACT_B)]
        assert a["active"] is True and a["resolved"] is True
        assert b["active"] is False and b["superseded_by"] == fid(fr, FACT_A)
        assert a["conflict"] is False and b["conflict"] is False
    finally:
        cleanup(fr)


def test_get_conflicts_grouping():
    fr = make_rag("off")
    try:
        fr.upsert_fact("dev1", FACT_A)
        fr.upsert_fact("dev1", FACT_B)
        groups = fr.get_conflicts("dev1")
        assert len(groups) == 1
        pair = set(groups[0]["pair"])
        assert pair == {fid(fr, FACT_A), fid(fr, FACT_B)}
        assert len(groups[0]["facts"]) == 2
    finally:
        cleanup(fr)


def test_unrelated_no_false_positive():
    fr = make_rag("off")
    try:
        fr.upsert_fact("dev1", FACT_A)
        fr.upsert_fact("dev1", FACT_UNREL)
        data = fr._get_mem("dev1")
        for f in data["facts"]:
            assert f.get("conflict", False) is False, f
    finally:
        cleanup(fr)


def run_all():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for t in tests:
        try:
            t()
            print("PASS", t.__name__)
        except Exception as e:
            failed += 1
            print("FAIL", t.__name__, "->", repr(e))
    if failed:
        print(f"\n{failed}/{len(tests)} FAILED")
        sys.exit(1)
    print(f"\nALL_FAMILY_CONFLICT_TESTS_PASS ({len(tests)} cases)")


if __name__ == "__main__":
    run_all()
