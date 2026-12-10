"""SLA 举证心跳 / 窗口可用率 / 样本不足诚实标注测试。"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fuguoai_core.utils import sla_evidence as se  # noqa: E402


def _use_tmp(monkeypatch, tmp_path):
    p = tmp_path / "heartbeats.jsonl"
    monkeypatch.setattr(se, "_path", lambda: str(p))
    monkeypatch.setattr(se, "_last_ts", 0.0)
    return p


def test_heartbeat_throttled(monkeypatch, tmp_path):
    p = _use_tmp(monkeypatch, tmp_path)
    assert se.record_heartbeat(now=1000.0) is True
    assert se.record_heartbeat(now=1050.0) is False   # 节流窗口内
    assert se.record_heartbeat(now=1090.0) is True    # 刚过 60s-2s
    rows = [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x]
    assert [r["ts"] for r in rows] == [1000, 1090]


def test_sla_full_window(monkeypatch, tmp_path):
    p = _use_tmp(monkeypatch, tmp_path)
    base = 1_700_000_000
    rows = [{"ts": base + i * 60, "pid": 1, "v": 1} for i in range(121)]
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    rep = se.compute_sla(days=1, now=base + 120 * 60 + 10)
    assert rep["insufficient_data"] is False
    assert rep["samples"] == 121
    assert rep["downtime_seconds"] == 0
    assert rep["availability"] == 1.0
    assert rep["meets_target"] is True
    assert "≤60s" in rep["measurement"]


def test_sla_gap_counts_as_downtime(monkeypatch, tmp_path):
    p = _use_tmp(monkeypatch, tmp_path)
    base = 1_700_000_000
    ts = [base + i * 60 for i in range(61)]
    # 中间插一个 10 分钟抓取空档：600s - 120s 宽限 = 480s 停机
    ts += [base + 4200 + i * 60 for i in range(61)]
    p.write_text("\n".join(json.dumps({"ts": t, "pid": 1, "v": 1}) for t in ts) + "\n",
                 encoding="utf-8")
    rep = se.compute_sla(days=1, now=ts[-1] + 10)
    assert rep["downtime_seconds"] == 480
    assert rep["max_gap_seconds"] == 600
    assert rep["availability"] < 1.0
    assert rep["meets_target"] is False


def test_sla_insufficient_data(monkeypatch, tmp_path):
    p = _use_tmp(monkeypatch, tmp_path)
    p.write_text(json.dumps({"ts": 1_700_000_000, "pid": 1, "v": 1}) + "\n", encoding="utf-8")
    rep = se.compute_sla(days=30, now=1_700_000_000 + 60)
    assert rep["insufficient_data"] is True
    assert rep["availability"] is None
    assert rep["meets_target"] is None


def test_wiring_anchor():
    root = Path(__file__).resolve().parents[1]
    server = (root / "fuguoai_core" / "http_server.py").read_text(encoding="utf-8")
    assert "record_heartbeat()" in server
    routes = (root / "fuguoai_core" / "api" / "sla_routes.py").read_text(encoding="utf-8")
    assert "/api/v1/admin/ops/sla" in routes
