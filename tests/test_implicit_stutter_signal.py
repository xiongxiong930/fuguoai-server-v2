"""隐式反馈的语音卡顿信号（loop 判据层）。

锁定：
  - stutter_signal 默认关 → 零行为变化（不产生 stutter 信号）
  - 开关开且本轮最大段间隔 >= gap_threshold → 产生负向 stutter 信号
  - 间隔未超标 → 不产生
  - 阈值边界、异常配置/属性 → 吞掉不抛
"""
import types

from fuguoai_core.utils import implicit_feedback as IF


class _InlineExecutor:
    def submit(self, fn, *a, **k):
        # 同步执行传入的 fn（已被 monkeypatch 成 fake_consume），避免真后台写盘
        return fn(*a, **k)


def _conn(max_gap):
    return types.SimpleNamespace(
        device_id="dev1",
        _ab_bucket="A",
        _implicit_prev_query=None,
        _implicit_pending_bargein=False,
        _tts_turn_max_gap=max_gap,
    )


def _run(monkeypatch, config, conn, captured):
    monkeypatch.setattr(IF, "_EXECUTOR", _InlineExecutor())
    # 拦截 _consume 记录真实 signals，而非依赖后台线程
    def fake_consume(c, cfg, bucket, dev, score, names, q):
        captured.append((score, list(names)))
    monkeypatch.setattr(IF, "_consume", fake_consume)
    IF.on_new_user_turn(conn, "今天天气怎么样", config)


def test_default_off_no_stutter(monkeypatch):
    captured = []
    cfg = {"implicit_feedback": {"enabled": True, "feed_neutral": True}}
    # 没有任何 stutter 配置 + 段间隔很大 → 不应有 stutter 信号
    # 注意前一句是信号，这里查询用中性词，靠 feed_neutral 触发结算
    conn = _conn(9.0)
    conn._implicit_prev_query = None
    _run(monkeypatch, cfg, conn, captured)
    assert captured and "stutter" not in captured[0][1]


def test_enabled_over_threshold_adds_negative(monkeypatch):
    captured = []
    cfg = {"implicit_feedback": {
        "enabled": True, "feed_neutral": True,
        "stutter_signal": {"enabled": True, "gap_threshold": 2.0, "penalty": 1.2},
    }}
    _run(monkeypatch, cfg, _conn(3.5), captured)
    assert captured and "stutter" in captured[0][1]
    # 基线 3.0 - 1.2 = 1.8
    assert abs(captured[0][0] - 1.8) < 1e-6


def test_enabled_below_threshold_no_signal(monkeypatch):
    captured = []
    cfg = {"implicit_feedback": {
        "enabled": True, "feed_neutral": True,
        "stutter_signal": {"enabled": True, "gap_threshold": 2.0},
    }}
    _run(monkeypatch, cfg, _conn(0.8), captured)
    assert captured and "stutter" not in captured[0][1]
    assert captured[0][0] == 3.0


def test_threshold_boundary_inclusive(monkeypatch):
    captured = []
    cfg = {"implicit_feedback": {
        "enabled": True, "feed_neutral": True,
        "stutter_signal": {"enabled": True, "gap_threshold": 2.0, "penalty": 1.0},
    }}
    _run(monkeypatch, cfg, _conn(2.0), captured)
    assert "stutter" in captured[0][1]


def test_missing_gap_attr_safe(monkeypatch):
    """conn 无 _tts_turn_max_gap 属性（旧路径未埋点）→ 不产生信号、不抛。"""
    captured = []
    cfg = {"implicit_feedback": {
        "enabled": True, "feed_neutral": True,
        "stutter_signal": {"enabled": True, "gap_threshold": 2.0},
    }}
    conn = _conn(0.0)
    delattr(conn, "_tts_turn_max_gap")
    _run(monkeypatch, cfg, conn, captured)
    assert "stutter" not in captured[0][1]


def test_bad_config_safe(monkeypatch):
    """异常阈值配置 → 吞掉异常，不影响其余信号结算。"""
    captured = []
    cfg = {"implicit_feedback": {
        "enabled": True, "feed_neutral": True,
        "stutter_signal": {"enabled": True, "gap_threshold": "not-a-number"},
    }}
    _run(monkeypatch, cfg, _conn(5.0), captured)
    assert captured  # 仍完成结算，未抛异常
