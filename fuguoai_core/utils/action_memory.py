"""行动→记忆回写闭环（11月范式·卡位B）：主动动作的结果回流成机制修订信号。

行业背景
--------
9 校综述的 HALO 诊断指出：行业最弱的两条通道是"记忆→感知"与"行动→记忆"——
25 项声称做了"行动→记忆"的系统里只有 15 项保留行动结果，能证明修订后被复用的
仅 4 项。我们同样缺失：proactive_engine 会主动问（record_said），但用户回应或
忽略从来不回流成"当初那条触发规则该不该继续"的信号。本模块补这一环。

闭环设计（零 token、默认关、不直接改机制）
-------------------------------------------
  1. record_emitted()：主动动作发出时记一条 emitted（reason/topic/ts）；
  2. record_response()：用户在该动作后的响应窗口内开口 → 记 responded，
     否则窗口到期记 ignored；
  3. signals()：按 topic 聚合"发出数 / 响应数 / 忽略率"；
  4. maybe_propose_demotion()：某 topic 忽略率超阈值且样本够 → 经 #215 沙盒
     propose() 生成"降权因子"提案进 proposed 区（status=proposed/auto_applied=false）。

**绝不直接改 proactive 配置 / prompt**：降权提案只进沙盒 proposed 区，采纳是人工决定，
与 #215 共用边界护栏（proactive.topic_demote_factor 必须在 boundaries 里声明）。

硬约束：默认关、零 token、异常全吞、append-only 审计、不阻塞主流程。
"""
from __future__ import annotations

import json
import os
import threading
import time
from typing import Any, Dict, List, Optional

_DIRNAME = "action_memory"
_EVENTS = "events.jsonl"
_WRITE_LOCK = threading.Lock()


def _get_project_dir() -> str:
    try:
        from fuguoai_config.config_loader import get_project_dir
        return get_project_dir()
    except Exception:
        return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _cfg(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    try:
        return (config or {}).get("action_memory", {}) or {}
    except Exception:
        return {}


def enabled(config: Optional[Dict[str, Any]]) -> bool:
    try:
        return bool(_cfg(config).get("enabled", False))
    except Exception:
        return False


def _path() -> str:
    return os.path.join(_get_project_dir(), "data", _DIRNAME, _EVENTS)


def _append(rows: List[Dict[str, Any]]) -> bool:
    try:
        p = _path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with _WRITE_LOCK:
            with open(p, "a", encoding="utf-8") as f:
                for row in rows:
                    f.write(json.dumps(row, ensure_ascii=False) + "\n")
        return True
    except Exception:
        return False


def _load_events() -> List[Dict[str, Any]]:
    try:
        p = _path()
        if not os.path.exists(p):
            return []
        out = []
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except Exception:
                    continue
        return out
    except Exception:
        return []


def record_emitted(config: Optional[Dict[str, Any]], device_id: str,
                   reason: str, topic: str, ts: int = 0) -> bool:
    """主动动作发出时记 emitted 事件。默认关时不记。"""
    if not enabled(config):
        return False
    return _append([{
        "ts": ts or int(time.time()),
        "device_id": str(device_id or ""),
        "event": "emitted",
        "reason": str(reason or "")[:60],
        "topic": str(topic or "")[:120],
    }])


def record_response(config: Optional[Dict[str, Any]], device_id: str,
                    topic: str = "", ts: int = 0) -> bool:
    """用户开口 → 记录一条 response（供 signals 配对最近一条同 topic 的 emitted）。"""
    if not enabled(config):
        return False
    return _append([{
        "ts": ts or int(time.time()),
        "device_id": str(device_id or ""),
        "event": "responded",
        "topic": str(topic or "")[:120],
    }])


def signals(device_id: str, config: Optional[Dict[str, Any]] = None,
            window_sec: int = 180) -> List[Dict[str, Any]]:
    """按 topic 聚合 行动→响应 信号，返回忽略率。零 token、纯本地统计。

    配对规则：一条 emitted 在 window_sec 内出现同设备任意 responded（topic 为空
    视为对所有 topic 生效，代表用户开口回应）→ 记响应，否则记忽略。
    """
    try:
        cfg = _cfg(config)
        window = max(30, int(cfg.get("response_window_sec", window_sec)))
        did = str(device_id or "")
        evs = [e for e in _load_events() if e.get("device_id") == did]
        emitted = sorted(
            [e for e in evs if e.get("event") == "emitted"],
            key=lambda e: int(e.get("ts", 0)),
        )
        responded = sorted(
            [e for e in evs if e.get("event") == "responded"],
            key=lambda e: int(e.get("ts", 0)),
        )
        # 一对一配对：一次用户开口只回应"窗口内最近的一条尚未被回应的 emitted"，
        # 否则一条 responded 会广播配给窗口内所有 emitted，把 1 次回应算成 N 次。
        # 带 topic 的响应优先配同 topic；空 topic（用户自然开口，主路径）配最近任意。
        by_topic: Dict[str, Dict[str, int]] = {}
        matched = set()
        for resp in responded:
            rt = int(resp.get("ts", 0))
            rtopic = str(resp.get("topic", ""))
            candidate_idx = -1
            candidate_ts = -1
            for idx, em in enumerate(emitted):
                if idx in matched:
                    continue
                ets = int(em.get("ts", 0))
                if not (0 <= rt - ets <= window):
                    continue
                if rtopic and str(em.get("topic", "")) != rtopic:
                    continue
                if ets > candidate_ts:
                    candidate_idx, candidate_ts = idx, ets
            if candidate_idx >= 0:
                matched.add(candidate_idx)
        for idx, em in enumerate(emitted):
            topic = str(em.get("topic", ""))
            acc = by_topic.setdefault(topic, {"emitted": 0, "responded": 0})
            acc["emitted"] += 1
            if idx in matched:
                acc["responded"] += 1
        out = []
        for topic, acc in by_topic.items():
            n = acc["emitted"]
            out.append({
                "topic": topic,
                "emitted": n,
                "responded": acc["responded"],
                "ignored": n - acc["responded"],
                "ignore_rate": round((n - acc["responded"]) / n, 4) if n else 0.0,
            })
        out.sort(key=lambda x: x["emitted"], reverse=True)
        return out
    except Exception:
        return []


def maybe_propose_demotion(config: Optional[Dict[str, Any]], device_id: str) -> List[Dict[str, Any]]:
    """对"样本够 + 忽略率超阈值"的 topic，经 #215 沙盒生成降权提案（proposed 区）。

    降权因子 = 1 - ignore_rate（忽略越多，未来触发权重越低）；只在
    proactive.topic_demote_factor 已在沙盒 boundaries 声明时才会成功 propose，
    否则沙盒拒绝（守用户边界）。返回成功生成的提案列表。
    """
    if not enabled(config):
        return []
    try:
        cfg = _cfg(config)
        min_samples = max(1, int(cfg.get("min_samples", 3)))
        floor = min(1.0, max(0.0, float(cfg.get("ignore_rate_floor", 0.6))))
        proposals = []
        for sig in signals(device_id, config):
            if sig["emitted"] < min_samples or sig["ignore_rate"] < floor:
                continue
            factor = round(1.0 - sig["ignore_rate"], 3)
            from fuguoai_core.utils.self_evolution_sandbox import propose
            p = propose(
                config, device_id, "proactive", "topic_demote_factor",
                factor, before_value=1.0,
                reason=f"topic={sig['topic']} 忽略率{sig['ignore_rate']}({sig['emitted']}次)",
                source="action_memory",
            )
            if p is not None:
                proposals.append(p)
        return proposals
    except Exception:
        return []
