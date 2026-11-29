"""动作非遗纠错：骨骼关键点模板库 + 实时比对 + 阈值。默认关。"""
import fuguoai_core.utils.motion_correction as mc

ON = {"motion_correction": {"enabled": True, "pass_ratio": 0.8}}
OFF = {"motion_correction": {"enabled": False}}

# 简化版 4 关键点：左手/右手/左肩/右肩（归一化坐标）
TPL = [[0.2, 0.3], [0.8, 0.3], [0.3, 0.5], [0.7, 0.5]]
NAMES = ["左手", "右手", "左肩", "右肩"]


def test_disabled_returns_disabled(tmp_path, monkeypatch):
    monkeypatch.setattr(mc, "_get_project_dir", lambda: str(tmp_path))
    assert mc.register_template(OFF, "bayi", "八佾舞", TPL) is None
    assert mc.compare(OFF, "bayi", TPL)["reason"] == "disabled"


def test_register_and_exact_match_passes(tmp_path, monkeypatch):
    monkeypatch.setattr(mc, "_get_project_dir", lambda: str(tmp_path))
    assert mc.register_template(ON, "bayi", "八佾舞·转身", TPL, 0.08, NAMES) is not None
    r = mc.compare(ON, "bayi", TPL)
    assert r["passed"] is True and r["pass_ratio"] == 1.0 and r["joint_count"] == 4
    assert r["errors"] == []


def test_deviation_detected_per_joint(tmp_path, monkeypatch):
    monkeypatch.setattr(mc, "_get_project_dir", lambda: str(tmp_path))
    mc.register_template(ON, "bayi", "八佾舞", TPL, 0.08, NAMES)
    obs = [[0.2, 0.3], [0.55, 0.3], [0.3, 0.5], [0.7, 0.5]]  # 右手差 0.25
    r = mc.compare(ON, "bayi", obs)
    assert r["passed"] is False
    assert len(r["errors"]) == 1 and r["errors"][0]["joint"] == "右手"
    assert r["errors"][0]["deviation"] > 0.08


def test_custom_tolerance_override(tmp_path, monkeypatch):
    monkeypatch.setattr(mc, "_get_project_dir", lambda: str(tmp_path))
    mc.register_template(ON, "bayi", "八佾舞", TPL, 0.08)
    obs = [[0.2, 0.3], [0.55, 0.3], [0.3, 0.5], [0.7, 0.5]]
    # 放宽容差到 0.3 → 通过
    r = mc.compare(ON, "bayi", obs, tolerance=0.3)
    assert r["passed"] is True and r["tolerance"] == 0.3


def test_missing_template_and_invalid_input(tmp_path, monkeypatch):
    monkeypatch.setattr(mc, "_get_project_dir", lambda: str(tmp_path))
    assert mc.compare(ON, "no_such", TPL)["reason"] == "template_missing"
    mc.register_template(ON, "bayi", "八佾舞", TPL)
    assert mc.compare(ON, "bayi", [])["reason"] == "invalid_keypoints"


def test_accepts_dict_keypoints(tmp_path, monkeypatch):
    monkeypatch.setattr(mc, "_get_project_dir", lambda: str(tmp_path))
    dict_points = [{"x": x, "y": y} for x, y in TPL]
    mc.register_template(ON, "bayi", "八佾舞", dict_points, 0.08)
    r = mc.compare(ON, "bayi", dict_points)
    assert r["passed"] is True


def test_snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr(mc, "_get_project_dir", lambda: str(tmp_path))
    mc.register_template(ON, "bayi", "八佾舞", TPL, 0.08)
    s = mc.snapshot(ON, "bayi")
    assert s["enabled"] is True and s["has_template"] is True and s["joint_count"] == 4
    assert mc.snapshot(OFF, "bayi")["enabled"] is False
