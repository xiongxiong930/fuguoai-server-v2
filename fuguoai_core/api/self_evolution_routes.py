"""自进化可观测 API（/api/v1/self-evolution）。

只读、按设备归属鉴权。把 CLI 体检能力暴露给看板/小程序，回答：
- 哪些自进化能力已开、哪些只是就位等流量；
- 该设备已攒了多少家庭事实/矛盾/纠错候选；
- 当前进程里有哪些相关 metrics 序列。

不写 config、不写知识库、不触发任何模型调用。
"""

import json
import logging
import os
from aiohttp import web

from fuguoai_config.config_loader import get_project_dir
from fuguoai_core.api.registry import register_routes
from fuguoai_core.device_access import DeviceBindingStore
from fuguoai_core.guards import api_guard
from fuguoai_core.utils.config_holder import get_config
from fuguoai_core.utils.family_rag import get_family_rag
from fuguoai_core.utils.metrics import METRICS
from fuguoai_core.utils.util import normalize_device_id

TAG = "self_evolution_routes"
logger = logging.getLogger(TAG)


def _dumps(o):
    return json.dumps(o, ensure_ascii=False)


def _err(status, message):
    return web.json_response({"code": status, "message": message}, status=status, dumps=_dumps)


def _ok(data):
    return web.json_response({"ok": True, "data": data}, dumps=_dumps)


def _resolve(request, raw_device_id):
    user = api_guard(request)
    if isinstance(user, web.Response):
        return user, None
    uid = (user or {}).get("user_id") or (user or {}).get("openid")
    did = normalize_device_id(raw_device_id)
    try:
        for d in DeviceBindingStore().list_all():
            if normalize_device_id(d.get("device_id", "")) == did:
                if d.get("user_id") == uid:
                    return None, did
                return _err(404, "设备不存在或无权访问"), None
    except Exception as e:
        logger.error(f"自进化体检归属查询失败: {e}")
        return _err(500, "归属查询失败"), None
    return _err(404, "设备不存在或无权访问"), None


def _cfg_bool(cfg, *keys):
    cur = cfg or {}
    for k in keys:
        if not isinstance(cur, dict):
            return False
        cur = cur.get(k) or {}
    return bool(cur)


def _verdict(on, count, expected_off=False):
    if expected_off:
        return "intentionally_off" if not on else "on_by_decision"
    if not on:
        return "off"
    return "ready" if count > 0 else "armed_empty"


def _global_experience_counts():
    d = os.path.join(get_project_dir(), "data", "global_experience")
    events = 0
    suggestions = 0
    try:
        p = os.path.join(d, "events.jsonl")
        if os.path.exists(p):
            with open(p, "r", encoding="utf-8", errors="replace") as f:
                events = sum(1 for line in f if line.strip())
        suggestions = len([n for n in os.listdir(d) if n.startswith("suggestions_") and n.endswith(".json")]) if os.path.isdir(d) else 0
    except Exception:
        pass
    return events, suggestions


def _metric_names(device_id):
    names = set()
    try:
        for src in (METRICS.snapshot_counters(), METRICS.snapshot_gauges()):
            for name, per_label in src.items():
                if not name.startswith("fuguoai_"):
                    continue
                if not any(k in name for k in ("implicit", "family_rag", "conflict", "correction", "ab_", "dialogue")):
                    continue
                if not per_label or device_id in per_label:
                    names.add(name)
    except Exception:
        pass
    return sorted(names)


def _count_jsonl(path):
    """只读数 JSONL 行数，异常返回 0。"""
    try:
        if not os.path.exists(path):
            return 0
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return sum(1 for line in f if line.strip())
    except Exception:
        return 0


def _l5_counts(device_id):
    """卡位A/B 数据盘点：沙盒审计/提案 + 行动→记忆事件。纯只读、异常吞。"""
    out = {"sandbox_audit": 0, "sandbox_proposals": 0,
           "action_events": 0, "action_emitted": 0, "action_responded": 0,
           "timing_total": 0, "timing_suppress": 0, "timing_defer": 0, "timing_downrank": 0,
           "erasure_events": 0, "erasure_facts": 0}
    try:
        root = get_project_dir()
        # 擦除审计（可核查可擦除链：删了什么/谁删/何时）
        from fuguoai_core.utils.memory_erasure_audit import audit_summary as _eras
        _es = _eras(device_id)
        out["erasure_events"] = _es["events"]
        out["erasure_facts"] = _es["facts_erased"]
        # 记忆→感知时机门审计（与模块 audit_counts 同路径，按 device 过滤）
        tg_path = os.path.join(root, "data", "memory_timing_gate", "audit.jsonl")
        if os.path.exists(tg_path):
            with open(tg_path, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        ev = json.loads(line)
                    except Exception:
                        continue
                    if device_id and ev.get("device_id") != device_id:
                        continue
                    d = ev.get("decision")
                    out["timing_total"] += 1
                    if d in ("suppress", "defer", "downrank"):
                        out["timing_" + d] += 1
        audit_path = os.path.join(root, "data", "self_evolution_sandbox", "audit.jsonl")
        out["sandbox_audit"] = _count_jsonl(audit_path)
        # 自己读审计数 proposed，路径与 root 统一（不依赖 sandbox 模块的 _get_project_dir，
        # 那在独立进程/测试里可能解析到不同根，导致计数错乱）。
        if os.path.exists(audit_path):
            with open(audit_path, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        if json.loads(line).get("action") == "proposed":
                            out["sandbox_proposals"] += 1
                    except Exception:
                        continue
        ap = os.path.join(root, "data", "action_memory", "events.jsonl")
        out["action_events"] = _count_jsonl(ap)
        if os.path.exists(ap):
            with open(ap, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        ev = json.loads(line)
                    except Exception:
                        continue
                    if ev.get("device_id") != device_id:
                        continue
                    if ev.get("event") == "emitted":
                        out["action_emitted"] += 1
                    elif ev.get("event") == "responded":
                        out["action_responded"] += 1
    except Exception:
        pass
    return out


def build_snapshot(device_id, config=None):
    cfg = config if config is not None else (get_config() or {})
    rag = cfg.get("FamilyRAG") if isinstance(cfg, dict) else {}
    rag = rag or {}
    store = get_family_rag()
    facts = conflicts = pending = []
    try:
        if store is not None:
            facts = store.list_facts(device_id) or []
            conflicts = store.get_conflicts(device_id) or []
            pending = store.list_pending_corrections(device_id) or []
    except Exception as e:
        logger.warning(f"自进化体检读取家庭数据失败 device={device_id}: {e}")

    active = [f for f in facts if isinstance(f, dict) and f.get("active") is not False]
    conflict_count = sum(1 for f in facts if isinstance(f, dict) and f.get("conflict"))
    events, suggestions = _global_experience_counts()
    promo = (cfg.get("ab_test") or {}).get("promotion") or {}
    implicit_on = _cfg_bool(cfg, "implicit_feedback", "enabled")
    promo_on = bool(promo.get("enabled"))
    judge_on = _cfg_bool(cfg, "dialogue_eval", "enabled")
    rag_on = bool(rag.get("enabled"))
    ge_on = _cfg_bool(cfg, "global_experience", "enabled")
    corr_on = _cfg_bool(cfg, "correction_loop", "enabled")
    prov = (rag.get("provenance") or {}) or {}
    sandbox = (cfg.get("self_evolution_sandbox") or {}) or {}
    action_mem = (cfg.get("action_memory") or {}) or {}
    timing = (cfg.get("memory_timing_gate") or {}) or {}
    sandbox_on = bool(sandbox.get("enabled"))
    action_on = bool(action_mem.get("enabled"))
    timing_on = bool(timing.get("enabled"))
    provenance_on = bool(prov.get("enabled", True)) and rag_on
    l5 = _l5_counts(device_id)
    explicit_facts = sum(1 for f in facts if isinstance(f, dict) and f.get("provenance", "explicit") == "explicit")
    inferred_facts = sum(1 for f in facts if isinstance(f, dict) and f.get("provenance") == "inferred")

    counts = {
        "facts": len(facts),
        "active_facts": len(active),
        "conflict_facts": conflict_count,
        "conflict_groups": len(conflicts),
        "pending_corrections": len(pending),
        "global_events": events,
        "global_suggestions": suggestions,
        "explicit_facts": explicit_facts,
        "inferred_facts": inferred_facts,
        "sandbox_audit_rows": l5["sandbox_audit"],
        "sandbox_proposals": l5["sandbox_proposals"],
        "action_events": l5["action_events"],
        "action_emitted": l5["action_emitted"],
        "action_responded": l5["action_responded"],
        "timing_decisions": l5["timing_total"],
        "timing_suppress": l5["timing_suppress"],
        "timing_defer": l5["timing_defer"],
        "timing_downrank": l5["timing_downrank"],
        "erasure_events": l5["erasure_events"],
        "erasure_facts": l5["erasure_facts"],
        # 授权覆盖率：带 provenance 来源标记的事实占比（可核查链 P0-1③）
        "provenance_coverage": round(
            (explicit_facts + inferred_facts) / len(facts), 3) if facts else 0.0,
    }
    # 三个 L5 新能力（可信执行环 / 元进化 / 记忆重构遗忘）：只读快照，异常吞。
    try:
        from fuguoai_core.utils import trusted_execution as _te, meta_evolution as _me, memory_consolidation as _mc
        tx = _te.snapshot()
        meta = _me.snapshot(cfg)
        mc = _mc.snapshot(cfg)
        counts["execution_overrides"] = tx["overrides_total"]
        # 授权天花板不变量核查（12-22 P0-1）：只读声明 + 历史拒绝/升级计数。
        counts["authorization_invariants"] = tx.get("authorization_invariants", {})
        counts["approval_denied_total"] = tx.get("approval_denied_total", 0)
        counts["approval_escalated_total"] = tx.get("approval_escalated_total", 0)
        counts["meta_rules_tracked"] = meta["rules_tracked"]
        counts["meta_stale_rules"] = meta["stale_rules"]
        counts["consolidation_enabled"] = 1 if mc["enabled"] else 0
    except Exception:
        counts.setdefault("execution_overrides", 0)
        counts.setdefault("authorization_invariants", {})
        counts.setdefault("approval_denied_total", 0)
        counts.setdefault("approval_escalated_total", 0)
        counts.setdefault("meta_rules_tracked", 0)
        counts.setdefault("meta_stale_rules", 0)
        counts.setdefault("consolidation_enabled", 0)
    # 记忆状态层（12-05/06/07 P1：关系边 + 历史事实 + stale）：只读快照，异常吞。
    try:
        from fuguoai_core.utils import family_rag as _fr
        _store = _fr.get_family_rag()
        _ms = _store.memory_state_snapshot(device_id) if _store is not None else {}
        _c = _ms.get("counts", {}) or {}
        counts["memory_current"] = int(_c.get("current", 0))
        counts["memory_former"] = int(_c.get("former", 0))
        counts["memory_hidden"] = int(_c.get("hidden", 0))
        counts["memory_stale"] = int(_ms.get("stale", 0))
        counts["memory_edges"] = int(_ms.get("edges", 0))
    except Exception:
        for _k in ("memory_current", "memory_former", "memory_hidden",
                   "memory_stale", "memory_edges"):
            counts.setdefault(_k, 0)
    # 未兑现承诺/待办状态层（12-08）：状态样本可观测（只记不挡，0 流量期不改行为）。
    try:
        from fuguoai_core.utils import open_loop_events as _ole
        _ols = _ole.snapshot(device_id)
        counts["open_loop_transitions"] = int(_ols.get("transitions", 0))
        counts["open_loop_open"] = int(_ols.get("open", 0))
        counts["open_loop_done"] = int(_ols.get("done", 0))
        counts["open_loop_broken"] = int(_ols.get("broken", 0))
        counts["open_loop_overdue"] = int(_ols.get("overdue", 0))
    except Exception:
        for _k in ("open_loop_transitions", "open_loop_open", "open_loop_done",
                   "open_loop_broken", "open_loop_overdue"):
            counts.setdefault(_k, 0)
    # 方向A-D（进化安全护栏/事后回验/回归门禁/能力侵蚀）：只读快照，异常吞。
    try:
        from fuguoai_core.utils import evolution_guard as _eg, posthoc_verification as _pv
        from fuguoai_core.utils import regression_gate as _rg, ability_erosion as _ae
        gs, ps = _eg.snapshot(cfg), _pv.snapshot(cfg)
        rs, es = _rg.snapshot(cfg), _ae.snapshot(cfg)
        counts["guard_redlines"] = gs["red_line_params"]
        counts["guard_audit"] = gs["audit_events"]
        counts["posthoc_watches"] = ps["watches"]
        counts["posthoc_rollback_suggested"] = ps["rollback_suggested"]
        counts["gate_checks"] = rs["checks"]
        counts["gate_blocked"] = rs["blocked"]
        counts["protected_facts"] = es["protected_facts"]
        counts["erosion_alerts"] = es["erosion_alerts"]
    except Exception:
        for _k in ("guard_redlines", "guard_audit", "posthoc_watches",
                   "posthoc_rollback_suggested", "gate_checks", "gate_blocked",
                   "protected_facts", "erosion_alerts"):
            counts.setdefault(_k, 0)
    growth = conflict_count + len(pending) + len(conflicts)
    caps = [
        {"name": "家庭 RAG", "on": rag_on, "count": len(active), "verdict": _verdict(rag_on, len(active))},
        # 隐式反馈只写进程内 metrics（重启清零），真实反馈已喂进全局经验并持久化；
        # 用 events 作代理计数，避免重启后误判 armed_empty。
        {"name": "隐式反馈", "on": implicit_on, "count": events,
         "verdict": _verdict(implicit_on, events)},
        {"name": "A/B 晋升", "on": promo_on, "count": 0, "verdict": _verdict(promo_on, 0)},
        {"name": "LLM 自评", "on": judge_on, "count": 0, "verdict": _verdict(judge_on, 0, expected_off=True)},
        {"name": "全局经验", "on": ge_on, "count": events, "verdict": _verdict(ge_on, events)},
        {"name": "纠错闭环", "on": corr_on, "count": len(pending), "verdict": _verdict(corr_on, len(pending))},
        {"name": "成长叙事", "on": rag_on, "count": growth, "verdict": _verdict(rag_on, growth)},
        {"name": "记忆可信层", "on": provenance_on, "count": explicit_facts + inferred_facts,
         "verdict": _verdict(provenance_on, explicit_facts + inferred_facts)},
        {"name": "L5 自演化沙盒", "on": sandbox_on, "count": l5["sandbox_proposals"],
         "verdict": "intentionally_off" if not sandbox_on else _verdict(sandbox_on, l5["sandbox_proposals"])},
        {"name": "行动→记忆回写", "on": action_on, "count": l5["action_events"],
         "verdict": _verdict(action_on, l5["action_events"])},
        {"name": "记忆→感知时机门", "on": timing_on, "count": l5["timing_total"],
         "verdict": "intentionally_off" if not timing_on else _verdict(timing_on, l5["timing_total"])},
        {"name": "擦除可核查链", "on": True, "count": l5["erasure_events"],
         "verdict": _verdict(True, l5["erasure_events"])},
        # 承诺状态样本（12-08）：常开只记不挡，攒真实流转数据为追问时机进化备料。
        # 0 流量期 verdict=armed_empty 是正确的（管道通、样本未攒够），不驱动行为。
        {"name": "承诺状态样本", "on": True, "count": counts.get("open_loop_transitions", 0),
         "verdict": _verdict(True, counts.get("open_loop_transitions", 0)),
         "hint": "只记不挡；攒够 10-20 条真实流转样本才评估追问时机进化，当前绝不驱动主动/召回"},
        {"name": "可信执行环", "on": bool(sandbox_on), "count": counts.get("execution_overrides", 0),
         "verdict": "intentionally_off" if not sandbox_on
         else _verdict(True, counts.get("execution_overrides", 0))},
        # 授权天花板不变量（12-22 P0-1）：常驻声明，不驱动任何行为；审计可核查。
        {"name": "授权天花板不可放大", "on": True,
         "count": counts.get("approval_denied_total", 0),
         "verdict": "armed_empty" if not counts.get("approval_denied_total", 0) else "ready",
         "hint": "批准只认带外 token；对话内容/转述不得扩容授权，不可评估即拒并升级。只读核查，不驱动行为"},
        {"name": "元进化(规则审计)", "on": bool(sandbox_on), "count": counts.get("meta_rules_tracked", 0),
         "verdict": "intentionally_off" if not sandbox_on
         else _verdict(True, counts.get("meta_rules_tracked", 0))},
        {"name": "记忆重构与遗忘", "on": bool(_cfg_bool(cfg, "memory_consolidation", "enabled")),
         "count": counts.get("consolidation_enabled", 0),
         "verdict": "intentionally_off" if not _cfg_bool(cfg, "memory_consolidation", "enabled") else "armed_empty"},
        {"name": "进化安全护栏", "on": bool(_cfg_bool(cfg, "evolution_guard", "enabled")),
         "count": counts.get("guard_redlines", 0),
         "verdict": "intentionally_off" if not _cfg_bool(cfg, "evolution_guard", "enabled")
         else _verdict(True, counts.get("guard_audit", 0))},
        {"name": "事后效果回验", "on": bool(_cfg_bool(cfg, "posthoc_verification", "enabled")),
         "count": counts.get("posthoc_watches", 0),
         "verdict": "intentionally_off" if not _cfg_bool(cfg, "posthoc_verification", "enabled")
         else _verdict(True, counts.get("posthoc_watches", 0))},
        {"name": "回归门禁", "on": bool(_cfg_bool(cfg, "regression_gate", "enabled")),
         "count": counts.get("gate_checks", 0),
         "verdict": "intentionally_off" if not _cfg_bool(cfg, "regression_gate", "enabled")
         else _verdict(True, counts.get("gate_checks", 0))},
        {"name": "能力侵蚀监控", "on": bool(_cfg_bool(cfg, "ability_erosion", "enabled")),
         "count": counts.get("protected_facts", 0),
         "verdict": "intentionally_off" if not _cfg_bool(cfg, "ability_erosion", "enabled")
         else _verdict(True, counts.get("erosion_alerts", 0))},
    ]
    return {
        "device_id": device_id,
        "data": counts,
        "capabilities": caps,
        "metrics": _metric_names(device_id),
        "rag_config": {
            "min_score": rag.get("min_score", 0),
            "intent_gate": rag.get("intent_gate", True),
            "extract": (rag.get("extract") or {}).get("enabled", False),
            "conflict_auto_resolve": rag.get("conflict_auto_resolve", "off"),
            "provenance": bool(prov.get("enabled", True)),
            "inferred_confidence": prov.get("inferred_confidence", 0.6),
        },
        "l5_config": {
            "sandbox_enabled": sandbox_on,
            "auto_apply": bool(sandbox.get("auto_apply", False)),
            "boundaries_declared": len((sandbox.get("boundaries") or {}) or {}),
            "action_memory_enabled": action_on,
            "response_window_sec": action_mem.get("response_window_sec", 180),
        },
    }


async def handle_health(request):
    err, did = _resolve(request, request.match_info["device_id"])
    if err:
        return err
    return _ok(build_snapshot(did))


async def handle_options(request):
    resp = web.Response(status=204)
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "GET, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "content-type, authorization"
    return resp


@register_routes
def register(app):
    app.router.add_get("/api/v1/self-evolution/{device_id}/health", handle_health)
    app.router.add_options("/api/v1/self-evolution/{device_id}/health", handle_options)
