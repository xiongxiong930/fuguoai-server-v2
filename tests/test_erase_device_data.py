"""跨模块擦除半径单测：只删本设备 / 他设备保留 / 审计留痕 / fail-soft。"""
import json
import os
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fuguoai_core.utils import erase_device_data as ed
from fuguoai_core.utils import memory_erasure_audit as audit


@pytest.fixture
def sandbox(monkeypatch):
    root = tempfile.mkdtemp(prefix="evo-erase-") + os.sep
    monkeypatch.setattr(ed, "_get_project_dir", lambda: root)
    # 审计模块单独取 project_dir，必须指向同一临时根，否则审计会写进真实 data/
    monkeypatch.setattr(audit, "_get_project_dir", lambda: root)
    return root


def _write_jsonl(root, parts, rows, bad_line=None):
    p = os.path.join(root, "data", *parts)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
        if bad_line:
            f.write(bad_line + "\n")
    return p


def _read_jsonl(p):
    out = []
    with open(p, "r", encoding="utf-8") as f:
        for x in f:
            if not x.strip():
                continue
            try:
                out.append(json.loads(x))
            except Exception:
                pass  # 坏行由 test_bad_line_preserved 单独验证
    return out


def _seed(root):
    ge = _write_jsonl(root, ("global_experience", "events.jsonl"), [
        {"dev": "d1", "text": "a"}, {"dev": "d2", "text": "b"},
        {"dev": "d1", "text": "c"},
    ], bad_line="{not json")
    am = _write_jsonl(root, ("action_memory", "events.jsonl"), [
        {"device_id": "d1", "x": 1},
        {"device_id": "d2", "x": 2},
        {"device_id": "d1", "x": 3},
    ])
    ae = _write_jsonl(root, ("ability_erosion", "audit.jsonl"), [
        {"device_id": "d1", "action": "alert"},
        {"device_id": "d2", "action": "alert"},
    ])
    pp = os.path.join(root, "data", "ability_erosion", "protected.json")
    with open(pp, "w", encoding="utf-8") as f:
        json.dump({
            "f1": {"fact_id": "f1", "device_id": "d1", "protected": True},
            "f2": {"fact_id": "f2", "device_id": "d2", "protected": True},
        }, f, ensure_ascii=False)
    return ge, am, ae, pp


def test_erase_only_target_device(sandbox):
    ge, am, ae, pp = _seed(sandbox)
    out = ed.erase_device_data("d1", "tester", "clear")
    assert out["errors"] == []
    assert out["results"] == {
        "global_experience_events": 2,
        "action_memory_events": 2,
        "ability_erosion_audit": 1,
        "ability_erosion_protected": 1,
    }
    assert out["total"] == 6

    # 目标设备行清空，其他设备原样保留
    assert [r["dev"] for r in _read_jsonl(ge)] == ["d2"]
    assert [r["device_id"] for r in _read_jsonl(am)] == ["d2"]
    assert [r["device_id"] for r in _read_jsonl(ae)] == ["d2"]
    with open(pp, encoding="utf-8") as f:
        doc = json.load(f)
    assert list(doc) == ["f2"]


def test_bad_line_preserved(sandbox):
    ge, _, _, _ = _seed(sandbox)
    ed.erase_device_data("d1", "tester")
    with open(ge, encoding="utf-8") as f:
        raw = f.read()
    assert "{not json" in raw  # 坏行不动，交原逻辑处理


def test_snapshot_before_after(sandbox):
    _seed(sandbox)
    before = ed.snapshot("d1")["counts"]
    assert before["global_experience_events"] == 2
    assert before["ability_erosion_protected"] == 1
    assert ed.snapshot("d2")["counts"]["global_experience_events"] == 1

    ed.erase_device_data("d1", "tester")
    after = ed.snapshot("d1")["counts"]
    assert all(v == 0 for v in after.values()), after
    assert ed.snapshot("d2")["counts"]["global_experience_events"] == 1


def test_audit_written_with_cascade_action(sandbox):
    _seed(sandbox)
    ed.erase_device_data("d1", "tester", "clear")
    rows = audit.read_audit("d1", limit=10)
    assert len(rows) == 1
    assert rows[0]["action"] == "cascade_clear"
    assert rows[0]["operator"] == "tester"
    assert rows[0]["count"] == 4
    ids = {f["id"] for f in rows[0]["facts"]}
    assert "global_experience_events" in ids
    assert "ability_erosion_protected" in ids

    # 摘要：cascade 事件单独计数，不混入 facts_erased（那是家庭事实数）
    s = audit.audit_summary("d1")
    assert s["cascade_clear"] == 1
    assert s["facts_erased"] == 0


def test_missing_files_fail_soft(sandbox):
    out = ed.erase_device_data("d1", "tester")
    assert out["total"] == 0
    assert out["errors"] == []
    assert all(v == 0 for v in out["results"].values())


def test_empty_device_id(sandbox):
    out = ed.erase_device_data("", "tester")
    assert out["errors"] == ["empty_device_id"]
    assert out["results"] == {}


def test_protected_atomic_failure_preserves_original(sandbox, monkeypatch):
    _, _, _, pp = _seed(sandbox)
    with open(pp, encoding="utf-8") as f:
        original = f.read()
    monkeypatch.setattr(ed, "_atomic_write_text", lambda *a, **k: False)
    out = ed.erase_device_data("d1", "tester")
    assert out["results"]["ability_erosion_protected"] == -1
    assert "ability_erosion_protected" in out["errors"]
    with open(pp, encoding="utf-8") as f:
        assert f.read() == original  # 写失败保留原文件，不留半截 JSON
