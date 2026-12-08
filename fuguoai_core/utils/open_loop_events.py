"""未兑现承诺/待办的状态流转事件流（12-08，零 token、只记不挡）。

为什么
------
open_loops 状态层（family_rag.add_open_loop/update_open_loop）本身是静态的：
登记→完成/食言→重开。但"进化"需要真实样本——将来要让
``memory_timing_gate`` 消费"承诺到期/该不该追问"信号，前提是攒够
10-20 条真实的状态流转数据，否则就是 0 数据期拍脑袋改召回（红线）。

本模块就是那个**攒样本**的层：
  - 每次状态流转 append 一条轻量事件（不记承诺原文，只记内容哈希 + 状态 + 逾期）；
  - 只读快照给体检 API 看完成率/逾期率，证明管道通；
  - 零 token、纯本地文件、append-only、异常全吞（绝不影响状态流转主流程）。

红线
----
  - 不驱动任何主动触发/追问/召回（0 真实流量期不改行为）；
  - 不记承诺原文（隐私：只记 sha1 前 12 位 + 设备 id）；
  - 事件只增不改不删（与擦除审计同构，但这是状态样本不是审计）。
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from typing import Any, Dict, List, Optional

_DIRNAME = "open_loops"
_EVENTS = "events.jsonl"
_WRITE_LOCK = threading.Lock()
_STATUSES = ("open", "done", "broken")


def _get_project_dir() -> str:
    try:
        from fuguoai_config.config_loader import get_project_dir
        return get_project_dir()
    except Exception:
        return ""


def _events_path() -> str:
    return os.path.join(_get_project_dir(), "data", _DIRNAME, _EVENTS)


def _content_hash(content: str, fact_id: str = "") -> str:
    """承诺原文不落盘，只记哈希（fact_id 参与，避免跨设备同文碰撞）。"""
    raw = f"{fact_id}|{content or ''}".encode("utf-8", errors="replace")
    return hashlib.sha1(raw).hexdigest()[:12]


def record_transition(device_id: str, fact_id: str, content: str,
                      status: str, due_at: int = 0,
                      created_at: int = 0) -> bool:
    """记一条承诺状态流转事件。异常全吞返回 False，绝不阻断状态流转主流程。"""
    try:
        if str(status or "") not in _STATUSES:
            return False
        now = int(time.time())
        due = int(due_at or 0)
        overdue = 0
        if due > 0:
            overdue = 1 if now > due else 0
        # 完成耗时：done/broken 时算距创建秒数（无创建时间记 0）
        elapsed = 0
        if status in ("done", "broken") and created_at > 0:
            elapsed = max(0, now - int(created_at))
        row = {
            "ts": now,
            "device_id": str(device_id or "")[:80],
            "fact": _content_hash(content, fact_id),
            "status": str(status),
            "due_at": due,
            "overdue": overdue,
            "elapsed": elapsed,
        }
        p = _events_path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with _WRITE_LOCK:
            with open(p, "a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        return True
    except Exception:
        return False


def read_events(device_id: str = "", limit: int = 200) -> List[Dict[str, Any]]:
    """只读事件流（倒序，最新在前）。异常返回 []。"""
    try:
        p = _events_path()
        if not os.path.exists(p):
            return []
        out: List[Dict[str, Any]] = []
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except Exception:
                    continue  # 坏行跳过，不污染样本
                if not isinstance(row, dict):
                    continue
                if device_id and str(row.get("device_id", "")) != str(device_id):
                    continue
                out.append(row)
        out.reverse()
        return out[:max(1, int(limit or 200))]
    except Exception:
        return []


def snapshot(device_id: str = "") -> Dict[str, int]:
    """只读体检：状态流转样本数/完成率/逾期数（0 数据期可核查管道是否通）。"""
    try:
        rows = read_events(device_id, limit=10000)
        out = {"transitions": len(rows), "open": 0, "done": 0, "broken": 0,
               "overdue": 0, "completed": 0}
        for r in rows:
            s = str(r.get("status", ""))
            if s in out:
                out[s] += 1
            out["overdue"] += int(r.get("overdue") or 0)
        out["completed"] = out["done"] + out["broken"]
        return out
    except Exception:
        return {"transitions": 0, "open": 0, "done": 0, "broken": 0,
                "overdue": 0, "completed": 0}
