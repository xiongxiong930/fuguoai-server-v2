# -*- coding: utf-8 -*-
"""自然语言记忆控制指令层（卡位 C 子项，2026-12-15）。

对标
----
MemCtrl（arXiv:2612.16892）：用户应能控制 agent 记忆——Incognito(不存) /
Forget(删) / Withhold(暂时不用) 三态。一手准则两条：
  - Enforcement：控制指令必须**改变记忆状态**（写时跳过 / 删 / 标暂时不可用），
    而不是被存成一条普通记忆；
  - Scope resolution：用 provenance 定位所有适用条目。

我方现状（回源 12-15 活代码）
----------------------------
状态机齐备：`memory_state.py:35 _HIDDEN_REASONS`(user_withdraw/erasure)、
`:61-84 classify_active`(hidden 永不召回)、`family_rag.remove_fact` /
`suspend_all`(suspend_reason)；`correction_loop.py:33 _NO_CONTENT` 却把
"不要了"直接丢弃，`:27-31 _LEADS` 只识别事实纠错 —— **有状态机，缺入口**。

本模块只补入口，且刻意保守（守先别固）
--------------------------------------
- 纯规则识别三类口语意图，**零 token、零延迟**（后台线程调用）；
- **只识别、不执行**：产出结构化意图 + 记入环形缓冲供管理端查看，
  **绝不直接删/改 family_rag 数据**。真正的 Enforcement 需后续确认后接；
  这与既有 correction_loop「只产待核候选、绝不自动采信」同构；
- 默认关：``memory_control.enabled=false`` 时不产出；
- fail-soft：异常全吞，绝不抛给对话路径。
"""
from __future__ import annotations

import re
import threading
import time
from collections import deque
from typing import Any, Deque, Dict, List, Optional

TAG = __name__

# 三类口语控制指令（长词优先，避免"别记"抢在"暂时别提"前命中）
# skip     = 本轮内容不要写入记忆（Incognito，写时跳过）
# withhold = 已存内容暂时别提（Withhold，标暂时不可用，不永久删）
# forget   = 已存内容忘掉/删掉（Forget，需人工确认后执行）
_PATTERNS: tuple = (
    ("withhold", ("暂时别提", "先别提", "暂时不要提", "暂时别说", "先别说", "暂时不提")),
    # forget = 针对「已存内容」的删除意图，只用明确的"忘/删"动词，
    # 不与 skip 的"别记"族抢（"别记了/不要记了"语义是 cancel 本轮写入，归 skip）。
    ("forget", ("忘掉", "忘了", "忘记", "删掉关于", "删除关于")),
    ("skip", ("别记了", "不要记了", "不用记了", "别记", "不要记", "不用记", "别存", "不要存", "别记住")),
)

# 环形缓冲：只留最近 N 条识别到的控制意图，供管理端核查（不落盘、不进召回）
_MAX_RECENT = 100
_recent: Deque[Dict[str, Any]] = deque(maxlen=_MAX_RECENT)
_recent_lock = threading.Lock()


def enabled(config: Optional[Dict[str, Any]]) -> bool:
    """默认关闭（守先别固）；显式配置 memory_control.enabled=true 才识别。"""
    try:
        return bool((config or {}).get("memory_control", {}).get("enabled", False))
    except Exception:
        return False


def _clean(text: Optional[str]) -> str:
    if not text:
        return ""
    return re.sub(r"\s+", "", str(text)).strip("，,。.!！?？：: ")


def detect(query: Optional[str]) -> Optional[Dict[str, str]]:
    """从用户话语里识别记忆控制意图。零 token、纯规则。

    Returns: ``{"action": skip|withhold|forget, "target": <指令后片段>}`` 或 None。
      - 只识别"动词 + 目标"，目标为空（如光说"忘掉"）也返回（action 有语义）；
      - 不判断目标是否真存在于记忆里（那是 Enforcement 层的事）；
      - 异常返回 None，绝不抛。
    """
    try:
        q = _clean(query)
        if not q:
            return None
        for action, keywords in _PATTERNS:
            for kw in keywords:
                k = _clean(kw)
                if q.startswith(k):
                    target = q[len(k):].strip("，,。.！!？?：: ")
                    return {"action": action, "target": target[:80]}
        return None
    except Exception:
        return None


def record(config, device_id: str, query: Optional[str]) -> Optional[Dict[str, str]]:
    """后台入口：识别意图 → 环形缓冲 + metric。不写 family_rag、不执行删除。

    返回识别到的意图或 None。全程异常吞掉。
    """
    if not enabled(config):
        return None
    try:
        intent = detect(query)
        if not intent:
            return None
        rec = {
            "device_id": str(device_id or ""),
            "action": intent["action"],
            "target": intent["target"],
            "ts": int(time.time()),
        }
        with _recent_lock:
            _recent.append(rec)
        try:
            from fuguoai_core.utils.metrics import METRICS
            METRICS.inc(
                "fuguoai_memory_control_intents_total",
                labels={"action": intent["action"]},
                help_text="自然语言记忆控制意图识别数（skip/withhold/forget；只识别不执行）",
            )
        except Exception:
            pass
        return intent
    except Exception:
        return None


def recent(device_id: str = "", limit: int = 20) -> List[Dict[str, Any]]:
    """管理端查看最近识别到的意图（只读副本）。device_id 非空时按设备过滤。"""
    try:
        with _recent_lock:
            items = list(_recent)
        if device_id:
            did = str(device_id)
            items = [r for r in items if r.get("device_id") == did]
        return items[-limit:]
    except Exception:
        return []
