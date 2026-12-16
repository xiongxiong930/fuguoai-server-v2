# -*- coding: utf-8 -*-
"""WS 鉴权拒绝可观测性回归（2026-12-15）。

12-15 深圳设备重连丢 token 被拒 8 次，只能靠翻日志发现。
本测试守住：拒绝原因被映射成固定枚举 label（不把 device_id 当 label
造成高基数），且 METRICS counter 按分类累加，/metrics 可直接读。

只观测、不放宽任何鉴权规则——放行/拒绝判定仍由 _handle_auth 负责。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# 与 test_ws_auth_impersonation 同款空壳：避免无关模块自动装配阻塞测试
import types
_conn_stub = types.ModuleType("fuguoai_core.connection")
_conn_stub.ConnectionHandler = object
sys.modules.setdefault("fuguoai_core.connection", _conn_stub)
_modinit_stub = types.ModuleType("fuguoai_core.utils.modules_initialize")
_modinit_stub.initialize_modules = lambda *a, **k: {}
sys.modules.setdefault("fuguoai_core.utils.modules_initialize", _modinit_stub)

from fuguoai_core.websocket_server import _auth_reject_category
from fuguoai_core.utils.metrics import METRICS


def test_reject_category_fixed_enum():
    """拒绝原因映射到固定枚举，未知原因归 other。"""
    assert _auth_reject_category("Bound device requires token (anonymous impersonation blocked)") == "bound_no_token"
    assert _auth_reject_category("Invalid token") == "invalid_token"
    assert _auth_reject_category("Invalid or unbound device token") == "invalid_token"
    assert _auth_reject_category("some brand new reason") == "other"
    assert _auth_reject_category("") == "other"


def test_no_device_id_in_label_key():
    """label 只含 reason 一个键，绝不把 device_id 塞进去（高基数防护）。"""
    before = dict(METRICS.snapshot_counters().get("fuguoai_ws_auth_rejected_total", {}))
    METRICS.inc(
        "fuguoai_ws_auth_rejected_total",
        labels={"reason": _auth_reject_category(
            "Bound device requires token device_id=f8:5b:1b:51:05:34"
        )},
        help_text="test",
    )
    after = METRICS.snapshot_counters()["fuguoai_ws_auth_rejected_total"]
    new_keys = set(after) - set(before)
    assert new_keys == {(("reason", "bound_no_token"),)}, new_keys
    # label key 里只有 reason，没有任何 device_id 片段
    assert all(all(k == "reason" for k, _ in key) for key in after), after


def test_counter_accumulates_per_category():
    """同类拒绝累加，不同类分开。"""
    before = dict(METRICS.snapshot_counters().get("fuguoai_ws_auth_rejected_total", {}))
    for _ in range(3):
        METRICS.inc("fuguoai_ws_auth_rejected_total", labels={"reason": "bound_no_token"})
    METRICS.inc("fuguoai_ws_auth_rejected_total", labels={"reason": "invalid_token"})
    after = METRICS.snapshot_counters()["fuguoai_ws_auth_rejected_total"]
    k_bound = (("reason", "bound_no_token"),)
    k_invalid = (("reason", "invalid_token"),)
    assert after[k_bound] == before.get(k_bound, 0) + 3
    assert after[k_invalid] == before.get(k_invalid, 0) + 1
