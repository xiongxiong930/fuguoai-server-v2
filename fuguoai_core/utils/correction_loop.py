"""纠错记忆闭环（P4 延伸，自进化）：从用户的否定轮里提取待核纠错候选。

动机
----
隐式反馈检测到 negation（"不对/错了/没听懂"）后，此前只扣分 + 喂 A/B + 采集，
**没记下"用户认为正确的是什么"**。本模块补这一跳：用户说"不对，爸爸对花粉不过敏"
时，用纯规则提取"爸爸对花粉不过敏"作为**待核纠错候选**，写入家庭 RAG 的 pending
区（active=False，不进正式召回），与旧事实形成矛盾对，走既有 P1 矛盾处置链。

这把隐式反馈从"测量"变成"改行为"，且给 P1 消费者提供了真实数据源。

硬约束
------
  - **零 token**：纯字符串规则（否定词表 + 前缀剥离），不调 LLM；
  - **零延迟**：只在 implicit_feedback 的后台线程 ``_consume`` 里调用，不占对话线程；
  - **保守**：只产"待核候选"、绝不自动采信；提不出实质片段就返回 None，不硬造；
  - **默认关闭**（守先别固）：``correction_loop.enabled=false`` 时不产出；
  - 隐私：候选与来源 query 截断；全部本地落盘、不联网；异常全吞。
"""

from __future__ import annotations

import re
from typing import Any, Dict, Optional, Tuple

# 否定/纠错引导词：命中后其后的片段视为用户给出的纠正（保守短清单，按长词优先剥离）
_LEADS = (
    "答非所问，", "答非所问,", "说错了，", "说错了,", "不对，", "不对,",
    "不是的，", "不是的,", "错了，", "错了,", "我说的是", "应该是",
    "其实是", "正确的是", "没有，", "没有,", "不对", "错了",
)
# 纯否定/无实质内容的兜底（这些不构成纠错候选）
_NO_CONTENT = {"不对", "错了", "不是的", "没听懂", "听不懂", "答非所问", "不要了", "没用"}

_MIN_LEN = 4       # 实质片段最短长度（去空白后），防"不对啊"这类噪声
_MAX_LEN = 80      # 候选最长长度


def _cfg(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    try:
        return (config or {}).get("correction_loop", {}) or {}
    except Exception:
        return {}


def enabled(config: Optional[Dict[str, Any]]) -> bool:
    try:
        return bool(_cfg(config).get("enabled", False))
    except Exception:
        return False


def _clean(text: Optional[str]) -> str:
    if not text:
        return ""
    return re.sub(r"\s+", "", str(text)).strip()


def extract_candidate(query: Optional[str]) -> Optional[str]:
    """从否定轮文本里提取纠错候选实质片段。零 token、纯规则、保守。

    返回候选文本或 None。只是"用户可能想纠正的内容"，绝不视为已确认事实。
    """
    try:
        q = _clean(query)
        if len(q) < 2:
            return None
        rest = q
        for lead in _LEADS:
            lead_clean = _clean(lead)
            if rest.startswith(lead_clean):
                rest = rest[len(lead_clean):]
                break
        # 去掉引导词后可能仍残留逗号/语气词
        rest = rest.strip("，,。.!！?？：: ")
        if rest in _NO_CONTENT or len(rest) < _MIN_LEN:
            return None
        return rest[:_MAX_LEN]
    except Exception:
        return None


def maybe_capture(config, device_id: str, query: Optional[str], had_negation: bool) -> Tuple[bool, Optional[str]]:
    """negation 轮的后台采集入口：提取候选 → 写家庭 RAG pending 区。

    返回 (是否写入, 候选文本)。全程异常吞掉，绝不抛给调用方。
    """
    if not had_negation or not enabled(config):
        return False, None
    try:
        cand = extract_candidate(query)
        if not cand:
            return False, None
        from fuguoai_core.utils.family_rag import get_family_rag
        store = get_family_rag()
        if store is None:
            return False, None
        rec = store.add_pending_correction(device_id, cand, source_query=query or "")
        ok = bool(rec)
        try:
            from fuguoai_core.utils.metrics import METRICS
            METRICS.inc(
                "fuguoai_correction_candidates_total",
                labels={"device_id": str(device_id or "")},
                help_text="纠错记忆闭环：提取并入库的待核纠错候选数",
            )
        except Exception:
            pass
        return ok, cand
    except Exception:
        return False, None
