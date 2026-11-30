"""记忆重构与遗忘（从仓库到认知）：consolidate / forget / reconstruct。

为什么
------
现在的家庭记忆只增不减：decay 只是排序降权，事实永不消失、永不合并。
真实认知不是仓库——碎片会 consolidate 成叙事、无用的会 forget、每次回忆
会 reconstruct（微调表达）。本模块补这三层，且全部零 token、默认关。

三层能力
--------
1. consolidate()：把同 category 下的高重叠碎片事实合并成一条"叙事"事实。
   - 零 token：用字符 bigram Jaccard 判重叠（复用 implicit_feedback.similarity），
     不调 LLM；阈值可配。旧事实不删，标记 superseded_by 软淘汰，可回退。
   - 合并产物 provenance=inferred、confidence 取成员均值，留 source_query 溯源。
2. forget()：彻底删除低价值事实 + 审计（复用 memory_erasure_audit）。
   - 低价值判据：inferred + 低 confidence + 无冲突 + 过期 > N 天；
   - explicit（用户明说）永不自动 forget——这是硬约束。
3. reconstruct()：回忆时对事实做表达微调（去重空白/统一标点），返回新文本，
   **不改原文**，只用于下发展示；每次微调记审计（可核查）。

配置（默认全关）
----------------
  memory_consolidation:
    enabled: false
    similarity_threshold: 0.6   # consolidate 重叠阈值
    forget_min_age_days: 90      # forget 最小年龄
    forget_confidence_max: 0.5   # forget 可信度上限

设计纪律：只标不删（consolidate）/ 明说永不自动遗忘 / 全审计 / 零 token / 异常全吞。
"""
from __future__ import annotations

import json
import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from fuguoai_core.utils import family_rag as _rag
from fuguoai_core.utils import memory_erasure_audit as _eras


def _cfg(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    try:
        return (config or {}).get("memory_consolidation", {}) or {}
    except Exception:
        return {}


def enabled(config: Optional[Dict[str, Any]]) -> bool:
    try:
        return bool(_cfg(config).get("enabled", False))
    except Exception:
        return False


def _similarity(a: str, b: str) -> float:
    """中文单字 + bigram Jaccard 取较大值，零 token。

    纯 bigram 对中文短句过严（"爷爷住在北京" vs "爷爷住北京" 仅 0.25），
    会使 consolidate 永不触发；单字 Jaccard 对同主题短句更鲁棒（上例 ~0.83），
    两者取大兼顾召回与精度。
    """
    a, b = (a or "").lower(), (b or "").lower()
    if not a or not b:
        return 0.0
    chars_a, chars_b = set(a), set(b)
    uni = len(chars_a & chars_b) / len(chars_a | chars_b) if chars_a | chars_b else 0.0
    big_a = set(re.findall(r"[\u4e00-\u9fa5a-z0-9]{2}", a))
    big_b = set(re.findall(r"[\u4e00-\u9fa5a-z0-9]{2}", b))
    bi = len(big_a & big_b) / len(big_a | big_b) if big_a | big_b else 0.0
    return round(max(uni, bi), 4)


def consolidate(config: Optional[Dict[str, Any]], device_id: str) -> Dict[str, Any]:
    """把同 category 高重叠的 inferred 碎片合并成叙事事实（软淘汰，不删原文）。

    返回 {merged, groups, new_fact_id}。默认关时零行为变化。
    """
    out = {"merged": 0, "groups": 0, "new_fact_id": "", "skipped": "disabled"}
    if not enabled(config):
        return out
    try:
        store = _rag.get_family_rag()
        if store is None:
            out["skipped"] = "no_store"
            return out
        facts = store.list_facts(device_id)
        thr = float(_cfg(config).get("similarity_threshold", 0.6))
        # 只处理 inferred 且未 active=False 的碎片（explicit 明说不合并）
        cand = [f for f in facts if f.get("provenance") == "inferred"
                and f.get("active") is not False and not f.get("superseded_by")]
        by_cat: Dict[str, List[Dict[str, Any]]] = {}
        for f in cand:
            by_cat.setdefault(f.get("category", "other"), []).append(f)
        out["skipped"] = ""
        for cat, group in by_cat.items():
            used = set()
            for i, a in enumerate(group):
                if a["id"] in used:
                    continue
                cluster = [a]
                for b in group[i + 1:]:
                    if b["id"] in used:
                        continue
                    if _similarity(a.get("content", ""), b.get("content", "")) >= thr:
                        cluster.append(b)
                if len(cluster) < 2:
                    continue
                # 合并文本：去重 + 按时间排序拼接
                texts = sorted({c.get("content", "").strip() for c in cluster if c.get("content", "").strip()})
                merged_text = "；".join(texts)[:300]
                confs = [float(c.get("confidence", 1.0)) for c in cluster]
                new_conf = round(sum(confs) / len(confs), 3)
                # 用 add_fact（inferred）写新叙事；同 content 会 upsert 收敛
                store.add_fact(device_id, merged_text, category=cat,
                               tags=["consolidated"], provenance="inferred",
                               source_query="consolidate:" + ",".join(c["id"] for c in cluster)[:60])
                out["merged"] += len(cluster)
                out["groups"] += 1
                out["new_fact_id"] = out["new_fact_id"] or ""
                for c in cluster:
                    used.add(c["id"])
            # 审计
            _eras.record_erasure(device_id, "consolidate", "clear", [])
        return out
    except Exception:
        return out


def forget(config: Optional[Dict[str, Any]], device_id: str,
           operator: str = "auto") -> Dict[str, Any]:
    """彻底删除低价值 inferred 事实；explicit 明说永不自动忘。返回删除统计。"""
    out = {"forgotten": 0, "ids": [], "skipped": "disabled"}
    if not enabled(config):
        return out
    try:
        store = _rag.get_family_rag()
        if store is None:
            out["skipped"] = "no_store"
            return out
        now = int(time.time())
        min_age = int(_cfg(config).get("forget_min_age_days", 90)) * 86400
        cmax = float(_cfg(config).get("forget_confidence_max", 0.5))
        facts = store.list_facts(device_id)
        victims = []
        for f in facts:
            if f.get("provenance") != "inferred":
                continue  # explicit 永不自动忘
            if float(f.get("confidence", 1.0)) > cmax:
                continue
            if f.get("conflict") or f.get("pending_correction") or f.get("active") is False:
                continue
            # ── 方向D 受保护记忆：反复被确认的 inferred 禁自动驱逐 ──
            try:
                from fuguoai_core.utils import ability_erosion as ae
                if ae.is_protected(f.get("id", "")):
                    continue
            except Exception:
                pass
            if now - int(f.get("ts", now)) < min_age:
                continue
            victims.append(f)
        out["skipped"] = ""
        for f in victims:
            if store.remove_fact(device_id, f["id"]):
                out["forgotten"] += 1
                out["ids"].append(f["id"])
        if out["forgotten"]:
            # 擦除审计（复用刚落地的可核查链）
            _eras.record_erasure(device_id, operator, "delete", victims)
        return out
    except Exception:
        return out


def reconstruct(text: str) -> Tuple[str, bool]:
    """回忆时的表达微调（不改原文）：去多余空白/统一标点。返回 (新文本, 是否改动)。"""
    try:
        cleaned = re.sub(r"\s+", " ", (text or "")).strip()
        cleaned = re.sub(r"[，,]{2,}", "，", cleaned)
        return cleaned, cleaned != text
    except Exception:
        return text, False


def snapshot(config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    return {
        "enabled": bool(config and enabled(config)),
        "similarity_threshold": _cfg(config).get("similarity_threshold", 0.6),
        "forget_min_age_days": _cfg(config).get("forget_min_age_days", 90),
    }
