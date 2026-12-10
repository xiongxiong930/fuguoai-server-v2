"""并发容量指标（合同量化验收）回归：在线数 / 峰值 / 建连 / 接管 / 下线。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fuguoai_core.utils.connection_registry import (  # noqa: E402
    ConnectionRegistry,
    _M_ONLINE, _M_PEAK, _M_TOTAL, _M_REPLACED, _M_OFFLINE,
)
from fuguoai_core.utils.metrics import METRICS  # noqa: E402


def _counter(name):
    return sum(METRICS.snapshot_counters().get(name, {}).values())


def _gauge(name):
    return max(METRICS.snapshot_gauges().get(name, {}).values() or [0])


def test_concurrency_metrics(monkeypatch):
    # 事件旁路不发真实消息，避免依赖 event_bus / device_bus
    monkeypatch.setattr("fuguoai_core.utils.connection_registry._publish", lambda e: None)
    reg = ConnectionRegistry()
    before_total, before_replaced, before_offline = (_counter(_M_TOTAL),
                                                     _counter(_M_REPLACED),
                                                     _counter(_M_OFFLINE))
    base_online = _gauge(_M_ONLINE)

    reg.mark_online("dev-a", "s-a", conn_uid="u-a")
    reg.mark_online("dev-b", "s-b", conn_uid="u-b")
    reg.mark_online("dev-c", "s-c", conn_uid="u-c")
    assert _gauge(_M_ONLINE) == base_online + 3
    assert _counter(_M_TOTAL) == before_total + 3
    assert _gauge(_M_PEAK) >= base_online + 3

    # 同设备新连接接管：计数+1，在线数不变
    reg.mark_online("dev-c", "s-c2", conn_uid="u-c2")
    assert _counter(_M_REPLACED) == before_replaced + 1
    assert _gauge(_M_ONLINE) == base_online + 3

    # 旧连接迟到断开不能注销新连接，也不计下线
    reg.mark_offline("dev-c", "s-c", conn_uid="u-c")
    assert _gauge(_M_ONLINE) == base_online + 3
    assert _counter(_M_OFFLINE) == before_offline

    reg.mark_offline("dev-c", "s-c2", conn_uid="u-c2")
    assert _gauge(_M_ONLINE) == base_online + 2
    assert _counter(_M_OFFLINE) == before_offline + 1

    # 收尾，避免污染同进程其他测试
    reg.mark_offline("dev-a", "s-a", conn_uid="u-a")
    reg.mark_offline("dev-b", "s-b", conn_uid="u-b")
    assert _gauge(_M_ONLINE) == base_online


def test_metrics_text_exposes_concurrency_series():
    text = METRICS.render()
    for name in (_M_ONLINE, _M_PEAK, _M_TOTAL, _M_REPLACED, _M_OFFLINE):
        assert name in text
