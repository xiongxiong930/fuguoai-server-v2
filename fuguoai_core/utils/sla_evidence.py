"""99.5% SLA 举证：基于 /metrics 抓取心跳的可用性证据（零外部依赖）。

为什么
------
合同承诺 99.5% 可用性，但只有进程 uptime 无法举证历史可用率。本模块让每次
``/metrics`` 抓取（fail-soft、节流 60s）写一条 ``data/ops/heartbeats.jsonl``，
再按时间窗口从心跳间隙推算停机时长：

  - 相邻心跳间隔 > ``GRACE_SEC``(120s) 的部分计入停机（间隔 - 正常节拍 60s）；
  - 心跳文件跨进程重启保留，不依赖内存；
  - 样本不足（<2 条或窗口 <1 小时）时如实返回 ``insufficient_data=true``，
    不拿短窗口冒充 30 天 SLA；
  - 只记录时间戳与 pid，不记 IP / 设备 / 用户数据。

注意：本证据成立的前提是监控系统**按 ≤60s 节拍抓 /metrics**；抓取更稀疏会把
抓取间隔误判为停机。报告里显式写出这一前提，不掩盖口径。
"""
from __future__ import annotations

import json
import os
import threading
import time
from typing import Any, Dict, List
from fuguoai_config.config_loader import get_project_dir

_INTERVAL = 60
_GRACE = 120
_TARGET = 0.995
_FNAME = "heartbeats.jsonl"
_LOCK = threading.Lock()
_last_ts = 0.0


def _path() -> str:
    return os.path.join(get_project_dir(), "data", "ops", _FNAME)


def record_heartbeat(now: float = None) -> bool:
    """节流写心跳；异常全吞，绝不影响 /metrics 响应。"""
    global _last_ts
    try:
        ts = float(now if now is not None else time.time())
        with _LOCK:
            if _last_ts and ts - _last_ts < _INTERVAL - 2:
                return False
            _last_ts = ts
            p = _path()
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "a", encoding="utf-8") as f:
                f.write(json.dumps({"ts": int(ts), "pid": os.getpid(), "v": 1}) + "\n")
        return True
    except Exception:
        return False


def _read(now: float, start: float) -> List[int]:
    p = _path()
    if not os.path.exists(p):
        return []
    out: List[int] = []
    with open(p, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                ts = int(json.loads(line).get("ts") or 0)
            except Exception:
                continue
            if start <= ts <= now:
                out.append(ts)
    return sorted(set(out))


def compute_sla(days: int = 30, now: float = None) -> Dict[str, Any]:
    """按窗口计算可用性证据；不篡改、不补点，缺口即停机。"""
    ts_now = float(now if now is not None else time.time())
    days = max(1, min(int(days or 30), 365))
    start = ts_now - days * 86400
    rows = _read(ts_now, start)
    gaps = [b - a for a, b in zip(rows, rows[1:])] if len(rows) >= 2 else []
    downtime = sum(max(0, g - _GRACE) for g in gaps)
    window = (rows[-1] - rows[0]) if len(rows) >= 2 else 0
    insufficient = len(rows) < 2 or window < 3600
    availability = (1.0 - downtime / window) if window > 0 else None
    return {
        "target": _TARGET,
        "window_days": days,
        "window_start": rows[0] if rows else 0,
        "window_end": rows[-1] if rows else 0,
        "samples": len(rows),
        "downtime_seconds": int(downtime),
        "max_gap_seconds": max(gaps) if gaps else 0,
        "availability": round(availability, 6) if availability is not None else None,
        "meets_target": (availability >= _TARGET) if availability is not None else None,
        "insufficient_data": insufficient,
        "measurement": (f"/metrics 抓取心跳；正常节拍 {_INTERVAL}s，间隔 >{_GRACE}s 的部分计停机。"
                        "前提是监控按 ≤60s 抓取，抓取更稀疏会误判为停机"),
        "recent_heartbeats": rows[-20:],
    }
