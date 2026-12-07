"""交互边界状态层单测（11-30 指引 5.1：暂停 / 关系终止，零 token，不删数据）。"""
import json
import os
import sys
import tempfile
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fuguoai_core.utils import interaction_boundary as ib


@pytest.fixture
def sandbox(monkeypatch):
    root = tempfile.mkdtemp(prefix="evo-boundary-") + os.sep
    monkeypatch.setattr(ib, "_get_project_dir", lambda: root)
    return root


def test_default_active_zero_behavior_change(sandbox):
    assert ib.get_state("d1")["status"] == "active"
    assert ib.is_quiet("d1") is False
    assert ib.status("d1")["quiet"] is False


def test_pause_indefinite_and_resume(sandbox):
    ib.pause("d1", "u1", 0)
    assert ib.is_quiet("d1") is True
    assert ib.status("d1")["resume_requires_explicit"] is False

    st = ib.resume("d1", "u1")
    assert st["status"] == "active"
    assert ib.is_quiet("d1") is False


def test_pause_with_duration_auto_expires(sandbox):
    now = int(time.time())
    ib.pause("d1", "u1", duration_seconds=60)
    assert ib.is_quiet("d1", now) is True
    # 到期后自动恢复，无需显式 resume
    assert ib.is_quiet("d1", now + 61) is False
    # 状态文件仍记 paused，但 quiet 已否——到期语义靠时间判定
    assert ib.status("d1", now + 61)["remaining_seconds"] == 0


def test_pause_rejects_invalid_duration(sandbox):
    assert ib.pause("d1", "u1", -1) is None
    assert ib.pause("d1", "u1", ib.MAX_PAUSE_SECONDS + 1) is None
    assert ib.get_state("d1")["status"] == "active"  # 非法值不改状态


def test_terminate_requires_explicit_restore(sandbox):
    ib.terminate("d1", "u1")
    assert ib.is_quiet("d1") is True
    st = ib.status("d1")
    assert st["status"] == "terminated"
    assert st["resume_requires_explicit"] is True
    # 终止没有 paused_until，不会随时间自动恢复
    assert ib.is_quiet("d1", int(time.time()) + 10 * 86400) is True

    ib.restore("d1", "u1")
    assert ib.is_quiet("d1") is False
    assert ib.status("d1")["status"] == "active"


def test_events_append_only_bounded(sandbox):
    for _ in range(25):
        ib.pause("d1", "u1", 0)
    st = ib.get_state("d1")
    assert len(st["events"]) == ib._KEEP_EVENTS
    assert st["events"][-1]["action"] == "pause"


def test_per_device_isolation(sandbox):
    ib.terminate("d1", "u1")
    assert ib.is_quiet("d1") is True
    assert ib.is_quiet("d2") is False


def test_bad_state_file_fails_open(sandbox):
    p = ib._path("d1")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        f.write("{not json")
    assert ib.is_quiet("d1") is False
    assert ib.get_state("d1")["status"] == "active"


def test_write_failure_reports_disk_truth(sandbox, monkeypatch):
    ib.pause("d1", "u1", 0)
    assert ib.get_state("d1")["status"] == "paused"
    monkeypatch.setattr(ib, "_write", lambda *a, **k: False)
    st = ib.resume("d1", "u1")
    # 写失败时返回磁盘真值（仍是 paused），绝不谎报已恢复
    assert st["status"] == "paused"
