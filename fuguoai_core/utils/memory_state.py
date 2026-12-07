"""记忆状态层：沿关系边展开 + 区分 active=False 语义（承接 12-05/06/07 P1，零 token）。

对标来源
--------
- 12-05 DUNE/DRM-bench：源事实更正后，派生结论未显式更正却仍陈旧；
- 12-06 OpenAI Agents API：可改写笔记（revision）与原始历史分离 + source 引用；
- 12-07 EvoMemState（arXiv:2611.03743）：SUPERSEDES/CONFLICTS 关系边 + 种子检索后
  沿边遍历，保留各自有效性，回答"以前 vs 现在"。

零 token 子集（只做这些）
------------------------
1. classify_active(fact, superseded_by_set) —— 区分 active=False 的三类语义：
   - 被替代的历史事实（id 出现在别人的 superseded_by 里）→ "former"，可适度召回；
   - 用户撤回/擦除（物理删除，库里已无）→ 自然不召回；
   - 关系终止软挂起 / 待核纠错 / unknown → "hidden"，永不召回。
2. expand_one_hop(seed_ids, facts) —— 沿 superseded_by / conflict_with 扩一跳，
   只附加、不改 top-k 排序；返回带 role=current|former|conflict 的结构化条目。
3. mark_stale(facts) —— 派生血缘：derived_from 指向的源事实若已 stale/supersede，
   把下游标 currentness=0 / stale。只标不改数据、不调 LLM。
4. snapshot(facts) —— 只读体检计数（current/former/hidden/stale/edge_counts）。

红线（与既有不变量对齐）
------------------------
- 不改 family_rag.retrieve/render 的任何行为：它返回 content 字符串、只召回 active=True；
  本模块是独立可选入口，默认关，供管理 API / 体检 / 未来 render 提案使用。
- 零 token：纯 dict 运算，不调 LLM、不调 embedding。
- 不改召回排序权重（沿边只进 proposed/展示层）。
- fail-soft：异常返回保守默认值（宁可不召回，绝不把挂起/纠错候选漏进 prompt）。
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Set, Tuple


# 永不召回的 active=False 语义（用户明确撤回 / 合规挂起 / 未复核候选）
_HIDDEN_REASONS = ("relationship_termination", "user_withdraw", "erasure")


def _id(f: Dict[str, Any]) -> str:
    return str(f.get("id", "") or "")


def _superseded_targets(facts: Iterable[Dict[str, Any]]) -> Set[str]:
    """被替代的历史事实 id 集合。

    回源 family_rag.py:435/719 的存储约定：override/supersede 时
    **败方**记 ``superseded_by = 胜方id`` 且 active=False。
    故"历史事实"是持有 superseded_by 字段的条目自身，不是它指向的目标。
    """
    out: Set[str] = set()
    for f in facts:
        if not isinstance(f, dict):
            continue
        if f.get("superseded_by"):
            fid = _id(f)
            if fid:
                out.add(fid)
    return out


def classify_active(fact: Dict[str, Any], superseded_by_set: Optional[Set[str]] = None,
                    superseded: Optional[Set[str]] = None) -> str:
    """判定一条事实的召回角色。

    Returns: "current" | "former" | "hidden"
      current : active=True 且无 stale → 正常召回
      former  : active=False 但被别人 superseded_by 指向 → 历史事实，可"曾经"召回
      hidden  : 软挂起 / 待核纠错 / 未知 → 永不召回（保守）
    """
    if not isinstance(fact, dict):
        return "hidden"
    # 明确撤回/挂起优先级最高：即使同时被 supersede 也不召回
    reason = str(fact.get("suspend_reason") or "")
    if reason in _HIDDEN_REASONS or reason:
        return "hidden"
    if fact.get("pending_correction"):
        return "hidden"
    if fact.get("active", True):
        return "current"
    superseded_set = superseded_by_set if superseded_by_set is not None else (superseded or set())
    if _id(fact) in superseded_set:
        return "former"
    return "hidden"


def expand_one_hop(seed_ids: Iterable[str], facts: List[Dict[str, Any]],
                   max_per_seed: int = 2) -> List[Dict[str, Any]]:
    """沿 superseded_by / conflict_with 各扩一跳。

    Args:
        seed_ids: 已检索到的 top-k 事实 id（顺序保留，排序不动）
        facts: 该设备全部事实（含 inactive）
        max_per_seed: 每个种子最多附加几条，防止边爆炸

    Returns:
        [{"id":..., "content":..., "role":current|former|conflict,
          "via":种子id, "edge":supersedes|conflicts_with,
          "provenance":..., "active":...}, ...]（种子自身不含）
    """
    by_id = {_id(f): f for f in facts if isinstance(f, dict)}
    superseded_set = _superseded_targets(facts)
    out: List[Dict[str, Any]] = []
    seen: Set[Tuple[str, str]] = set()
    for sid in seed_ids:
        seed = by_id.get(sid)
        if not isinstance(seed, dict):
            continue
        added = 0
        # ① supersede 边（存储约定：败方.superseded_by = 胜方id）
        #    - 种子.superseded_by=[X] → 种子是历史，X 是现在的版本（former→current）
        #    - 某条 Y.superseded_by=[种子] → Y 是被种子替代的历史（former）
        neighbors: List[Tuple[str, str]] = []
        for x in (seed.get("superseded_by") or []):
            if isinstance(x, str) and x:
                neighbors.append((x, "superseded_by"))
        for f in facts:
            if not isinstance(f, dict):
                continue
            if sid in (f.get("superseded_by") or []):
                neighbors.append((_id(f), "superseded_by"))
        for x in (seed.get("conflict_with") or []):
            if isinstance(x, str) and x:
                neighbors.append((x, "conflict_with"))
        for nid, edge in neighbors:
            if added >= max_per_seed:
                break
            key = (sid, nid)
            if key in seen or nid == sid:
                continue
            nf = by_id.get(nid)
            if not isinstance(nf, dict):
                continue
            seen.add(key)
            role = ("conflict" if edge == "conflict_with"
                    else classify_active(nf, superseded_set))
            out.append({
                "id": nid,
                "content": str(nf.get("content", "") or ""),
                "role": role,
                "via": sid,
                "edge": edge,
                "provenance": str(nf.get("provenance", "explicit") or "explicit"),
                "active": bool(nf.get("active", True)),
            })
            added += 1
    return out


def mark_stale(facts: List[Dict[str, Any]]) -> Dict[str, Any]:
    """派生血缘 stale 传播（零 token，只标不删）。

    规则：一条事实的 derived_from 指向的源事实若已被 supersede / 自身 stale /
    reason 命中 hidden，则该事实标 currentness=0 / stale=True。
    derived_from 支持 str 或 list[str]（抽取端只记 id 引用，零 token）。

    Returns: {"stale_ids": set, "checked": int, "edges": int}（内存态，不改原 dict）
    """
    by_id = {_id(f): f for f in facts if isinstance(f, dict)}
    superseded_set = _superseded_targets(facts)
    stale_ids: Set[str] = set()
    checked = 0
    edges = 0
    # 先标直接 hidden/stale 的源（superseded 目标 = 历史，本身 stale）
    for f in facts:
        if not isinstance(f, dict):
            continue
        fid = _id(f)
        if (fid in superseded_set or f.get("stale")
                or str(f.get("currentness", 1)) == "0"
                or classify_active(f, superseded_set) == "hidden"):
            stale_ids.add(fid)
    # 迭代传播（派生可链状）：最多 len(facts) 轮收敛，正常 2~3 轮
    for _ in range(len(facts) + 1):
        changed = False
        for f in facts:
            if not isinstance(f, dict):
                continue
            fid = _id(f)
            if fid in stale_ids:
                continue
            checked += 1
            deps = f.get("derived_from") or []
            if isinstance(deps, str):
                deps = [deps]
            for dep in deps:
                edges += 1
                if isinstance(dep, str) and dep in stale_ids:
                    stale_ids.add(fid)
                    changed = True
                    break
        if not changed:
            break
    return {"stale_ids": stale_ids, "checked": checked, "edges": edges}


def entries_for_display(facts: List[Dict[str, Any]],
                        seed_ids: Iterable[str],
                        include_former: bool = True) -> List[Dict[str, Any]]:
    """给管理 API/导出用的展示条目：种子（current）+ 沿边一跳（former/conflict）。

    不进 family_rag.retrieve 的 prompt 注入路径；调用方决定要不要展示。
    include_former=False 时只显示 current + conflict（最保守）。
    """
    by_id = {_id(f): f for f in facts if isinstance(f, dict)}
    superseded_set = _superseded_targets(facts)
    stale_ids: Set[str] = set()
    try:
        stale_ids = set(mark_stale(facts)["stale_ids"])
    except Exception:
        pass
    out: List[Dict[str, Any]] = []
    for sid in seed_ids:
        f = by_id.get(sid)
        # stale=源事实已被更正：不作为 current 展示（沿边的 former 仍可展示历史脉络）
        if (isinstance(f, dict) and sid not in stale_ids
                and classify_active(f, superseded_set) == "current"):
            out.append({
                "id": sid, "content": str(f.get("content", "") or ""),
                "role": "current", "via": "", "edge": "seed",
                "provenance": str(f.get("provenance", "explicit") or "explicit"),
                "active": True,
            })
    for e in expand_one_hop(seed_ids, facts):
        if e["role"] == "former" and not include_former:
            continue
        out.append(e)
    return out


def snapshot(facts: List[Dict[str, Any]]) -> Dict[str, Any]:
    """只读体检：各角色条数 + 边统计 + stale 数（0 数据期可核查管道是否通）。"""
    superseded_set = _superseded_targets(facts)
    counts = {"current": 0, "former": 0, "hidden": 0}
    for f in facts:
        role = classify_active(f, superseded_set)
        counts[role] = counts.get(role, 0) + 1
    st = mark_stale(facts)
    edge_count = 0
    for f in facts:
        if not isinstance(f, dict):
            continue
        edge_count += len([x for x in (f.get("superseded_by") or []) if isinstance(x, str)])
        edge_count += len([x for x in (f.get("conflict_with") or []) if isinstance(x, str)])
        edge_count += len([x for x in (f.get("derived_from") or []) if isinstance(x, str)])
    return {
        "counts": counts,
        "edges": edge_count,
        "stale": len(st["stale_ids"]),
        "total": len(facts),
    }
