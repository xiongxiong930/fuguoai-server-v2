"""双机相触配对：会话+nonce校验+幂等解锁+冷却。默认关。"""
import fuguoai_core.utils.device_pairing as dp

ON = {"device_pairing": {"enabled": True, "session_ttl_sec": 60, "cooldown_sec": 300}}
OFF = {"device_pairing": {"enabled": False}}


def test_disabled_rejects(tmp_path, monkeypatch):
    monkeypatch.setattr(dp, "_get_project_dir", lambda: str(tmp_path))
    assert dp.start_session(OFF, "A", "B", "n1") is None


def test_start_session_validation(tmp_path, monkeypatch):
    monkeypatch.setattr(dp, "_get_project_dir", lambda: str(tmp_path))
    s = dp.start_session(ON, "A", "B", "n1")
    assert s is not None and s["status"] == "pending"
    assert s["device_a"] == "A" and s["device_b"] == "B"
    assert dp.start_session(ON, "A", "A", "n1") is None  # 不能自己和自己
    assert dp.start_session(ON, "", "B", "n1") is None


def test_touch_unlocks_hidden_fragments(tmp_path, monkeypatch):
    monkeypatch.setattr(dp, "_get_project_dir", lambda: str(tmp_path))
    s = dp.start_session(ON, "A", "B", "n1")
    r = dp.confirm_touch(ON, s["session_id"], "n1", "ep1")
    assert r is not None
    assert "A" in r["fragments"] and "B" in r["fragments"]
    assert "仅 A 可见" in r["fragments"]["A"]
    assert "仅 B 可见" in r["fragments"]["B"]


def test_wrong_nonce_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(dp, "_get_project_dir", lambda: str(tmp_path))
    s = dp.start_session(ON, "A", "B", "right")
    assert dp.confirm_touch(ON, s["session_id"], "wrong") is None


def test_unlock_is_idempotent(tmp_path, monkeypatch):
    monkeypatch.setattr(dp, "_get_project_dir", lambda: str(tmp_path))
    s = dp.start_session(ON, "A", "B", "n1")
    r1 = dp.confirm_touch(ON, s["session_id"], "n1", "ep1")
    r2 = dp.confirm_touch(ON, s["session_id"], "n1", "ep1")
    assert r1["unlock_id"] == r2["unlock_id"]
    assert len(dp.list_unlocked()) == 1


def test_cooldown_after_unlock(tmp_path, monkeypatch):
    monkeypatch.setattr(dp, "_get_project_dir", lambda: str(tmp_path))
    s = dp.start_session(ON, "A", "B", "n1")
    dp.confirm_touch(ON, s["session_id"], "n1", "ep1")
    assert dp.is_cooling_down("A", "B") is True
    assert dp.is_cooling_down("C", "D") is False


def test_expired_session_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(dp, "_get_project_dir", lambda: str(tmp_path))
    s = dp.start_session(ON, "A", "B", "n1")
    # 手动把会话过期时间改到过去
    doc = dp._load()
    doc["sessions"][s["session_id"]]["expires_at"] = 0
    dp._save(doc)
    assert dp.confirm_touch(ON, s["session_id"], "n1") is None


def test_list_unlocked_by_device_and_snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr(dp, "_get_project_dir", lambda: str(tmp_path))
    s = dp.start_session(ON, "A", "B", "n1")
    dp.confirm_touch(ON, s["session_id"], "n1", "ep1")
    assert len(dp.list_unlocked("A")) == 1
    assert len(dp.list_unlocked("Z")) == 0
    snap = dp.snapshot(ON, "A")
    assert snap["enabled"] is True and snap["unlocked"] == 1 and snap["device_unlocked"] == 1
