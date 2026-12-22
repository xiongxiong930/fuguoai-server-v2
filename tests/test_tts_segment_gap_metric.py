"""TTS 段间空窗观测指标（loop 可观测性地基）。

锁定 _observe_segment_gap 的行为：
  - 首段（无时间戳基准 / 首段标记未置）不产生观测
  - 非首段按相邻交付间隔观测，值正确
  - 异常间隔（负值/跨轮残留 >60s）丢弃
  - 埋点异常绝不外抛（TTS 热路径零中断）
"""
import time
import types

from fuguoai_core.providers.tts.base import TTSProviderBase


class _FakeMetrics:
    def __init__(self):
        self.observed = []

    def observe(self, name, value, labels=None, help_text=None):
        self.observed.append((name, value, labels, help_text))


class _Bare:
    """只绑定被测方法，不实例化抽象基类（避免重依赖）。"""

    _observe_segment_gap = TTSProviderBase._observe_segment_gap

    def __init__(self):
        self.conn = types.SimpleNamespace(stop_event=types.SimpleNamespace(is_set=lambda: False))


def _patch_metrics(monkeypatch, fake):
    mod = types.ModuleType("fuguoai_core.utils.metrics")
    mod.METRICS = fake
    monkeypatch.setitem(__import__("sys").modules, "fuguoai_core.utils.metrics", mod)


def _run(monkeypatch, fake, instance, first_seg_done):
    _patch_metrics(monkeypatch, fake)
    instance._tts_first_seg_mark_done = first_seg_done
    instance._observe_segment_gap()


def test_first_segment_no_observation(monkeypatch):
    fake = _FakeMetrics()
    p = _Bare()
    # 首段：还没记基准
    monkeypatch.setattr(time, "monotonic", lambda: 100.0)
    _run(monkeypatch, fake, p, first_seg_done=True)
    assert fake.observed == []
    assert p._tts_last_seg_deliver_ts == 100.0


def test_second_segment_observes_gap(monkeypatch):
    fake = _FakeMetrics()
    p = _Bare()
    clock = {"t": 100.0}
    monkeypatch.setattr(time, "monotonic", lambda: clock["t"])

    _run(monkeypatch, fake, p, first_seg_done=True)   # 首段，记基准
    clock["t"] = 103.2                                # 3.2s 后第二段
    _run(monkeypatch, fake, p, first_seg_done=True)

    assert len(fake.observed) == 1
    name, val, labels, help_text = fake.observed[0]
    assert name == "fuguoai_tts_segment_gap_seconds"
    assert abs(val - 3.2) < 1e-6
    assert "攒字空窗" in help_text


def test_multi_segments_each_gap(monkeypatch):
    fake = _FakeMetrics()
    p = _Bare()
    clock = {"t": 10.0}
    monkeypatch.setattr(time, "monotonic", lambda: clock["t"])
    _run(monkeypatch, fake, p, first_seg_done=True)  # 基准 10.0
    for nxt in (11.0, 14.5, 15.0):                   # gap 1.0 / 3.5 / 0.5
        clock["t"] = nxt
        _run(monkeypatch, fake, p, first_seg_done=True)
    vals = [v for _, v, _, _ in fake.observed]
    assert len(vals) == 3
    assert abs(vals[0] - 1.0) < 1e-6
    assert abs(vals[1] - 3.5) < 1e-6
    assert abs(vals[2] - 0.5) < 1e-6


def test_flag_not_done_skips_observation(monkeypatch):
    """首段标记未置（首句尚未交付）时不观测，只更新基准。"""
    fake = _FakeMetrics()
    p = _Bare()
    clock = {"t": 5.0}
    monkeypatch.setattr(time, "monotonic", lambda: clock["t"])
    _run(monkeypatch, fake, p, first_seg_done=False)
    clock["t"] = 8.0
    _run(monkeypatch, fake, p, first_seg_done=False)
    assert fake.observed == []


def test_abnormal_gap_dropped(monkeypatch):
    """异常间隔（>60s，疑似跨轮残留）丢弃。"""
    fake = _FakeMetrics()
    p = _Bare()
    clock = {"t": 0.0}
    monkeypatch.setattr(time, "monotonic", lambda: clock["t"])
    _run(monkeypatch, fake, p, first_seg_done=True)
    clock["t"] = 120.0
    _run(monkeypatch, fake, p, first_seg_done=True)
    assert fake.observed == []


def test_metric_failure_never_raises(monkeypatch):
    """埋点内部异常被吞，不影响 TTS 热路径。"""
    class _Broken:
        def observe(self, *a, **k):
            raise RuntimeError("metrics down")

    _patch_metrics(monkeypatch, _Broken())
    p = _Bare()
    p._tts_last_seg_deliver_ts = 1.0
    p._tts_first_seg_mark_done = True
    monkeypatch.setattr(time, "monotonic", lambda: 2.0)
    p._observe_segment_gap()  # 不得抛异常
