#!/usr/bin/env python3
"""自进化能力体检：一条命令看清"代码在不在 / 配置开没开 / 数据攒没攒"。

只读，不改配置、不写数据、不调 LLM。可在任意装有 PyYAML 的环境运行：
    python3 tools/self_evolution_health.py --root /opt/fuguoai-server
    python3 tools/self_evolution_health.py --root /opt/fuguoai-server --format json

设计目标：解决"系统不完整不敢推出去"的疑虑——把 11 月落地的自进化链路
逐项摆出来，区分三类状态：
  - ready          已开且已有数据
  - armed_empty    已开但还没数据（等真实流量，不是故障）
  - off / decision_pending / broken
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request
from typing import Any, Dict, List, Optional

try:
    import yaml
except ImportError:
    print("需要 PyYAML", file=sys.stderr)
    raise


def deep_merge(base: Dict[str, Any], over: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(base or {})
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config(root: str) -> Dict[str, Any]:
    merged: Dict[str, Any] = {}
    for rel in ("config.yaml", os.path.join("data", ".config.yaml")):
        p = os.path.join(root, rel)
        if not os.path.exists(p):
            continue
        try:
            with open(p, "r", encoding="utf-8") as f:
                doc = yaml.safe_load(f) or {}
            if isinstance(doc, dict):
                merged = deep_merge(merged, doc)
        except Exception:
            pass
    return merged


def section(cfg: Dict[str, Any], *keys: str) -> Dict[str, Any]:
    cur: Any = cfg
    for k in keys:
        if not isinstance(cur, dict):
            return {}
        cur = cur.get(k) or {}
    return cur if isinstance(cur, dict) else {}


def flag(cfg: Dict[str, Any], *keys: str) -> bool:
    cur: Any = cfg
    for k in keys:
        if not isinstance(cur, dict):
            return False
        cur = cur.get(k)
    return bool(cur)


def files_in(d: str, suffix: str) -> List[str]:
    if not os.path.isdir(d):
        return []
    return [os.path.join(d, n) for n in os.listdir(d) if n.endswith(suffix)]


def family_counts(root: str) -> Dict[str, int]:
    d = os.path.join(root, "data", "family_rag")
    out = {"facts": 0, "active": 0, "pending": 0, "conflict": 0, "conflicts": 0}
    for p in files_in(d, ".json"):
        try:
            with open(p, "r", encoding="utf-8", errors="replace") as f:
                doc = json.load(f) or {}
        except Exception:
            continue
        facts = doc.get("facts") if isinstance(doc, dict) else None
        if not isinstance(facts, list):
            continue
        out["facts"] += len(facts)
        out["active"] += sum(1 for x in facts if isinstance(x, dict) and x.get("active") is not False)
        out["pending"] += sum(1 for x in facts if isinstance(x, dict) and x.get("pending_correction"))
        out["conflict"] += sum(1 for x in facts if isinstance(x, dict) and x.get("conflict"))
        try:
            from collections import defaultdict
            pairs: Dict[Any, int] = defaultdict(int)
            for x in facts:
                if isinstance(x, dict) and x.get("conflict"):
                    for y in (x.get("conflict_with") or []):
                        pairs[tuple(sorted((str(x.get("id", "")), str(y))))] += 1
            out["conflicts"] += len(pairs)
        except Exception:
            pass
    return out


def ge_counts(root: str) -> Dict[str, int]:
    d = os.path.join(root, "data", "global_experience")
    ev = os.path.join(d, "events.jsonl")
    lines = 0
    if os.path.exists(ev):
        try:
            with open(ev, "r", encoding="utf-8", errors="replace") as f:
                lines = sum(1 for line in f if line.strip())
        except Exception:
            lines = 0
    return {"events": lines, "suggestions": len(files_in(d, ".json"))}


def other_counts(root: str) -> Dict[str, int]:
    return {
        "ab_promotions": len(files_in(os.path.join(root, "data", "ab_promotions"), ".json")),
        "proactive_devices": len(files_in(os.path.join(root, "data", "proactive"), ".json")),
    }


def erasure_counts(root: str) -> Dict[str, int]:
    """擦除审计计数：事件数 + 被擦除事实条数（append-only jsonl）。"""
    out = {"events": 0, "facts_erased": 0}
    p = os.path.join(root, "data", "memory_erasure", "audit.jsonl")
    if not os.path.exists(p):
        return out
    try:
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                out["events"] += 1
                try:
                    out["facts_erased"] += int(json.loads(line).get("count", 0) or 0)
                except Exception:
                    pass
    except Exception:
        pass
    return out


def l5_counts(root: str) -> Dict[str, int]:
    """卡位A/B 数据盘点：沙盒审计/提案 + 行动→记忆事件（只读）。"""
    out = {"sandbox_audit": 0, "sandbox_proposals": 0,
           "action_events": 0, "action_emitted": 0, "action_responded": 0,
           "timing_total": 0, "timing_suppress": 0, "timing_defer": 0, "timing_downrank": 0}
    tp = os.path.join(root, "data", "memory_timing_gate", "audit.jsonl")
    if os.path.exists(tp):
        try:
            with open(tp, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        ev = json.loads(line)
                    except Exception:
                        continue
                    d = ev.get("decision")
                    out["timing_total"] += 1
                    if d in ("suppress", "defer", "downrank"):
                        out["timing_" + d] += 1
        except Exception:
            pass
    ap = os.path.join(root, "data", "self_evolution_sandbox", "audit.jsonl")
    if os.path.exists(ap):
        try:
            with open(ap, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    out["sandbox_audit"] += 1
                    try:
                        if json.loads(line).get("action") == "proposed":
                            out["sandbox_proposals"] += 1
                    except Exception:
                        pass
        except Exception:
            pass
    ep = os.path.join(root, "data", "action_memory", "events.jsonl")
    if os.path.exists(ep):
        try:
            with open(ep, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    out["action_events"] += 1
                    try:
                        ev = json.loads(line)
                        if ev.get("event") == "emitted":
                            out["action_emitted"] += 1
                        elif ev.get("event") == "responded":
                            out["action_responded"] += 1
                    except Exception:
                        pass
        except Exception:
            pass
    return out


def l5_new_counts(root: str) -> Dict[str, int]:
    """三方向只读盘点：可信执行环 overrides + 元进化规则数/stale（不改数据）。

    刻意直接读文件、不 import 业务模块，保持 CLI 在任意 PyYAML 环境可跑。
    """
    out = {"execution_overrides": 0, "meta_rules_tracked": 0, "meta_stale_rules": 0}
    d = os.path.join(root, "data", "self_evolution_sandbox")
    op = os.path.join(d, "overrides.json")
    if os.path.exists(op):
        try:
            with open(op, "r", encoding="utf-8", errors="replace") as f:
                doc = json.load(f)
            if isinstance(doc, dict):
                out["execution_overrides"] = len(doc)
        except Exception:
            pass
    rp = os.path.join(d, "rule_usage.jsonl")
    if os.path.exists(rp):
        agg: Dict[str, Dict[str, int]] = {}
        try:
            with open(rp, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        ev = json.loads(line)
                    except Exception:
                        continue
                    k = str(ev.get("mechanism", "")) + "|" + str(ev.get("rule", ""))
                    r = agg.setdefault(k, {"evals": 0, "hits": 0})
                    r["evals"] += 1
                    r["hits"] += 1 if ev.get("hit") else 0
            out["meta_rules_tracked"] = len(agg)
            out["meta_stale_rules"] = sum(1 for r in agg.values()
                                          if r["evals"] >= 5 and r["hits"] == 0)
        except Exception:
            pass
    return out


def next_gen_counts(root: str) -> Dict[str, Dict[str, int]]:
    """方向A-D 只读盘点：各能力 append-only 审计文件计数（纯读文件，不 import 模块）。"""
    out = {
        "guard": {"red_line_params": 0, "audit_events": 0},
        "posthoc": {"watches": 0, "rollback_suggested": 0, "verdict_ok": 0},
        "gate": {"checks": 0, "blocked": 0},
        "erosion": {"protected_facts": 0, "erosion_alerts": 0},
    }

    def count_lines(path, actions=None):
        n = 0
        if not os.path.exists(path):
            return 0
        try:
            for line in open(path, "r", encoding="utf-8", errors="replace"):
                line = line.strip()
                if not line:
                    continue
                if actions is None:
                    n += 1
                else:
                    try:
                        if json.loads(line).get("action") in actions:
                            n += 1
                    except Exception:
                        pass
        except Exception:
            pass
        return n

    gp = os.path.join(root, "data", "evolution_guard", "audit.jsonl")
    out["guard"]["audit_events"] = count_lines(gp)
    # 红线参数数从 config 读（CLI 已加载 cfg，这里只放计数占位由 build_report 填）
    pp = os.path.join(root, "data", "posthoc_verification", "audit.jsonl")
    out["posthoc"]["watches"] = count_lines(pp, {"watch"})
    out["posthoc"]["rollback_suggested"] = count_lines(pp, {"rollback_suggested"})
    out["posthoc"]["verdict_ok"] = count_lines(pp, {"verdict_ok"})
    rp = os.path.join(root, "data", "regression_gate", "audit.jsonl")
    out["gate"]["checks"] = count_lines(rp, {"gate_check"})
    out["gate"]["blocked"] = 0
    if os.path.exists(rp):
        for line in open(rp, "r", encoding="utf-8", errors="replace"):
            try:
                ev = json.loads(line)
                if ev.get("action") == "gate_check" and not ev.get("ok"):
                    out["gate"]["blocked"] += 1
            except Exception:
                pass
    ep = os.path.join(root, "data", "ability_erosion", "audit.jsonl")
    out["erosion"]["erosion_alerts"] = count_lines(ep, {"erosion_alert"})
    pf = os.path.join(root, "data", "ability_erosion", "protected.json")
    if os.path.exists(pf):
        try:
            doc = json.load(open(pf, "r", encoding="utf-8"))
            out["erosion"]["protected_facts"] = sum(1 for v in doc.values()
                                                     if isinstance(v, dict) and v.get("protected"))
        except Exception:
            pass
    return out


def fetch_metrics(base_url: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    url = base_url.rstrip("/") + "/metrics"
    try:
        with urllib.request.urlopen(url, timeout=2) as r:
            text = r.read().decode("utf-8", errors="replace")
    except Exception:
        return out
    for line in text.splitlines():
        if not line or line.startswith("#") or "{" not in line or " " not in line:
            continue
        name = line.split("{", 1)[0].strip()
        val = line.rsplit(" ", 1)[-1].strip()
        if name.startswith("fuguoai_"):
            out[name] = val
    return out


def verdict(config_on: bool, count: int, files_ok: bool = True,
            expected_off: bool = False) -> str:
    if expected_off:
        return "intentionally_off" if not config_on else "on_by_decision"
    if not files_ok:
        return "broken"
    if not config_on:
        return "off"
    return "ready" if count > 0 else "armed_empty"


def build_report(root: str, base_url: str) -> Dict[str, Any]:
    cfg = load_config(root)
    fam = family_counts(root)
    ge = ge_counts(root)
    other = other_counts(root)
    l5 = l5_counts(root)
    erasure = erasure_counts(root)
    l5new = l5_new_counts(root)
    nextgen = next_gen_counts(root)
    metrics = fetch_metrics(base_url)

    utils = os.path.join(root, "fuguoai_core", "utils")
    api = os.path.join(root, "fuguoai_core", "api")
    f_ok = all(os.path.exists(os.path.join(utils, n)) for n in (
        "implicit_feedback.py", "global_experience.py", "correction_loop.py",
        "family_rag.py", "ab_promotion.py"))
    l5_ok = all(os.path.exists(os.path.join(utils, n)) for n in (
        "self_evolution_sandbox.py", "action_memory.py"))
    r_ok = os.path.exists(os.path.join(api, "family_knowledge_routes.py"))
    h_ok = os.path.exists(os.path.join(api, "self_evolution_routes.py"))

    implicit_on = flag(cfg, "implicit_feedback", "enabled")
    promo = section(cfg, "ab_test", "promotion")
    promo_on = bool(promo.get("enabled"))
    judge_on = flag(cfg, "dialogue_eval", "enabled")
    rag = section(cfg, "FamilyRAG")
    rag_on = bool(rag.get("enabled"))
    ge_on = flag(cfg, "global_experience", "enabled")
    corr_on = flag(cfg, "correction_loop", "enabled")
    aec = section(cfg, "server_aec")
    prov = section(cfg, "FamilyRAG", "provenance")
    prov_on = bool(prov.get("enabled", True)) and rag_on
    sandbox = section(cfg, "self_evolution_sandbox")
    sandbox_on = bool(sandbox.get("enabled"))
    consolidation_on = bool(section(cfg, "memory_consolidation").get("enabled"))
    action_mem = section(cfg, "action_memory")
    action_on = bool(action_mem.get("enabled"))
    timing_on = flag(cfg, "memory_timing_gate", "enabled")
    # 方向A-D：on 读配置、snap 读文件计数、ok 检查模块文件存在
    guard_on = flag(cfg, "evolution_guard", "enabled")
    posthoc_on = flag(cfg, "posthoc_verification", "enabled")
    gate_on = flag(cfg, "regression_gate", "enabled")
    erosion_on = flag(cfg, "ability_erosion", "enabled")
    voice_guard_on = flag(cfg, "voice_param_guard", "enabled")
    guard_snap, posthoc_snap = nextgen["guard"], nextgen["posthoc"]
    gate_snap, erosion_snap = nextgen["gate"], nextgen["erosion"]
    # 红线参数数从配置读（CLI 纯读文件不 import 模块）
    guard_snap["red_line_params"] = sum(
        len(v) for v in (section(cfg, "evolution_guard", "red_lines") or {}).values()
        if isinstance(v, list))
    ng_ok = all(os.path.exists(os.path.join(utils, n)) for n in (
        "evolution_guard.py", "posthoc_verification.py", "regression_gate.py", "ability_erosion.py"))
    guard_ok = posthoc_ok = gate_ok = erosion_ok = ng_ok

    growth = fam["conflict"] + fam["pending"]
    caps = [
        {"name": "隐式反馈", "config": "implicit_feedback.enabled", "on": implicit_on,
         "detail": "计数取全局经验持久化(metrics 重启清零)",
         # 隐式反馈只写进程内 metrics（重启清零）；真实反馈已喂进全局经验并持久化，
         # 用 events 作代理，避免重启后误判 armed_empty。
         "count": ge["events"], "verdict": verdict(implicit_on, ge["events"], f_ok)},
        {"name": "A/B 晋升(只读建议)", "config": "ab_test.promotion.enabled", "on": promo_on,
         "detail": "auto_promote=%s" % bool(promo.get("auto_promote", False)),
         "count": other["ab_promotions"],
         "verdict": verdict(promo_on, other["ab_promotions"], f_ok)},
        {"name": "LLM 对话自评", "config": "dialogue_eval.enabled", "on": judge_on,
         "count": sum(1 for k in metrics if k.startswith("fuguoai_dialogue_")),
         "verdict": verdict(judge_on, 0, True, expected_off=True)},
        {"name": "家庭 RAG", "config": "FamilyRAG.enabled", "on": rag_on,
         "detail": "min_score=%s intent_gate=%s extract=%s decay=%s conflict_auto_resolve=%s" % (
             rag.get("min_score", 0), rag.get("intent_gate", True),
             (rag.get("extract") or {}).get("enabled", False),
             (rag.get("decay") or {}).get("enabled", False),
             rag.get("conflict_auto_resolve", "off")),
         "count": fam["active"], "verdict": verdict(rag_on, fam["active"], f_ok)},
        {"name": "矛盾检测/处置", "config": "FamilyRAG.conflict_detect",
         "on": bool(rag.get("conflict_detect", True)), "count": fam["conflicts"],
         "verdict": verdict(bool(rag.get("conflict_detect", True)), fam["conflicts"], r_ok)},
        {"name": "全局经验聚合", "config": "global_experience.enabled", "on": ge_on,
         "count": ge["events"], "verdict": verdict(ge_on, ge["events"], f_ok)},
        {"name": "纠错闭环", "config": "correction_loop.enabled", "on": corr_on,
         "count": fam["pending"], "verdict": verdict(corr_on, fam["pending"], f_ok)},
        {"name": "成长叙事数据", "config": "家庭事实+矛盾+纠错", "on": rag_on and r_ok,
         "count": growth, "verdict": verdict(rag_on and r_ok, growth, r_ok)},
        {"name": "服务端 AEC", "config": "server_aec.enabled", "on": bool(aec.get("enabled")),
         "detail": "mode=%s" % aec.get("mode", "MISSING"), "count": 0,
         "verdict": "decision_pending" if not aec.get("enabled") else "armed_empty"},
        {"name": "记忆可信层", "config": "FamilyRAG.provenance.enabled", "on": prov_on,
         "detail": "inferred_confidence=%s" % prov.get("inferred_confidence", 0.6),
         "count": fam["facts"], "verdict": verdict(prov_on, fam["facts"], f_ok)},
        {"name": "L5 自演化沙盒", "config": "self_evolution_sandbox.enabled", "on": sandbox_on,
         "detail": "auto_apply=%s boundaries=%d" % (
             bool(sandbox.get("auto_apply", False)),
             len(section(cfg, "self_evolution_sandbox", "boundaries"))),
         "count": l5["sandbox_proposals"],
         "verdict": "intentionally_off" if not sandbox_on else verdict(sandbox_on, l5["sandbox_proposals"], l5_ok)},
        {"name": "行动→记忆回写", "config": "action_memory.enabled", "on": action_on,
         "detail": "window=%ss" % action_mem.get("response_window_sec", 180),
         "count": l5["action_events"], "verdict": verdict(action_on, l5["action_events"], l5_ok)},
        {"name": "记忆→感知时机门", "config": "memory_timing_gate.enabled", "on": timing_on,
         "detail": "只挡主动不挡问答 suppress=%d/defer=%d/downrank=%d" % (
             l5["timing_suppress"], l5["timing_defer"], l5["timing_downrank"]),
         "count": l5["timing_total"],
         "verdict": "intentionally_off" if not timing_on else verdict(timing_on, l5["timing_total"], l5_ok)},
        {"name": "擦除可核查链", "config": "memory_erasure_audit(总是记)", "on": True,
         "detail": "erasures=%d facts_erased=%d" % (erasure["events"], erasure["facts_erased"]),
         "count": erasure["events"], "verdict": verdict(True, erasure["events"], True)},
        {"name": "可信执行环", "config": "self_evolution_sandbox.enabled", "on": sandbox_on,
         "detail": "approve→execute→verify→rollback；读 overrides.json",
         "count": l5new["execution_overrides"],
         "verdict": "intentionally_off" if not sandbox_on
         else verdict(True, l5new["execution_overrides"], l5_ok)},
        {"name": "元进化(规则审计)", "config": "self_evolution_sandbox.enabled", "on": sandbox_on,
         "detail": "rules=%d stale=%d（评估≥5次零命中）" % (
             l5new["meta_rules_tracked"], l5new["meta_stale_rules"]),
         "count": l5new["meta_rules_tracked"],
         "verdict": "intentionally_off" if not sandbox_on
         else verdict(True, l5new["meta_rules_tracked"], l5_ok)},
        {"name": "记忆重构与遗忘", "config": "memory_consolidation.enabled", "on": consolidation_on,
         "detail": "consolidate/forget/reconstruct；explicit 永不自动忘",
         "count": 1 if consolidation_on else 0,
         "verdict": "intentionally_off" if not consolidation_on else "armed_empty"},
        {"name": "进化安全护栏", "config": "evolution_guard.enabled", "on": guard_on,
         "detail": "红线硬锁+血缘追溯；execute 前拦截",
         "count": guard_snap["red_line_params"],
         "verdict": "intentionally_off" if not guard_on
         else verdict(True, guard_snap["audit_events"], guard_ok)},
        {"name": "事后效果回验", "config": "posthoc_verification.enabled", "on": posthoc_on,
         "detail": "观察窗 satisfaction 下跌自动 rollback 建议",
         "count": posthoc_snap["watches"],
         "verdict": "intentionally_off" if not posthoc_on
         else verdict(True, posthoc_snap["watches"], posthoc_ok)},
        {"name": "回归门禁", "config": "regression_gate.enabled", "on": gate_on,
         "detail": "golden set 通过率退化即拒提案",
         "count": gate_snap["checks"],
         "verdict": "intentionally_off" if not gate_on
         else verdict(True, gate_snap["checks"], gate_ok)},
        {"name": "能力侵蚀监控", "config": "ability_erosion.enabled", "on": erosion_on,
         "detail": "protected=%d alerts=%d" % (
             erosion_snap["protected_facts"], erosion_snap["erosion_alerts"]),
         "count": erosion_snap["protected_facts"],
         "verdict": "intentionally_off" if not erosion_on
         else verdict(True, erosion_snap["erosion_alerts"], erosion_ok)},
        {"name": "语音参数落地护栏", "config": "voice_param_guard.enabled", "on": voice_guard_on,
         "detail": "白名单只含语音参数+改幅上限+设备豁免+人在回路(建议不自动生效)",
         "count": 1 if os.path.exists(os.path.join(utils, "voice_param_guard.py")) else 0,
         "verdict": "intentionally_off" if not voice_guard_on
         else verdict(True, 1, os.path.exists(os.path.join(utils, "voice_param_guard.py")))},
    ]
    return {
        "root": root,
        "metrics_endpoint": base_url.rstrip("/") + "/metrics",
        "metrics_reachable": bool(metrics),
        "files": {"utils_ok": f_ok, "routes_ok": r_ok, "l5_ok": l5_ok, "health_api_ok": h_ok},
        "data": {"family": fam, "global_experience": ge, "l5": l5,
                 "memory_erasure": erasure, "l5_new": l5new, "next_gen": nextgen, **other},
        "capabilities": caps,
        "metrics": dict(sorted(metrics.items())),
    }


def render_markdown(rep: Dict[str, Any]) -> str:
    lines = [
        "# 自进化体检报告",
        "",
        "- 根目录：`%s`" % rep["root"],
        "- 指标端点：`%s`（%s）" % (
            rep["metrics_endpoint"], "可达" if rep["metrics_reachable"] else "不可达"),
        "- 文件：utils=%s / routes=%s / L5模块=%s / 体检API=%s" % (
            "OK" if rep["files"]["utils_ok"] else "MISSING",
            "OK" if rep["files"]["routes_ok"] else "MISSING",
            "OK" if rep["files"].get("l5_ok") else "MISSING",
            "OK" if rep["files"].get("health_api_ok") else "MISSING"),
        "",
        "## 能力矩阵",
        "",
        "| 能力 | 配置 | 状态 | 计数 | 备注 |",
        "|---|---|---|---:|---|",
    ]
    for c in rep["capabilities"]:
        lines.append("| %s | `%s` | %s | %d | %s |" % (
            c["name"], c["config"], c["verdict"], c["count"], c.get("detail", "")))
    d = rep["data"]
    lines += [
        "",
        "## 数据盘点",
        "",
        "- 家庭事实：%d（active=%d / pending=%d / conflict=%d / 去重矛盾对=%d）" % (
            d["family"]["facts"], d["family"]["active"], d["family"]["pending"],
            d["family"]["conflict"], d["family"]["conflicts"]),
        "- 全局经验：事件 %d / 建议 %d" % (
            d["global_experience"]["events"], d["global_experience"]["suggestions"]),
        "- A/B 晋升产物：%d；proactive 设备：%d" % (
            d["ab_promotions"], d["proactive_devices"]),
        "- L5 沙盒：审计 %d 行 / 提案 %d；行动→记忆：事件 %d（发出 %d / 响应 %d）" % (
            d["l5"]["sandbox_audit"], d["l5"]["sandbox_proposals"],
            d["l5"]["action_events"], d["l5"]["action_emitted"], d["l5"]["action_responded"]),
        "- 擦除审计：%d 次 / 擦除事实 %d 条（可核查可擦除链）" % (
            d["memory_erasure"]["events"], d["memory_erasure"]["facts_erased"]),
        "",
        "## 口径",
        "",
        "- `ready`=已开且有数据；`armed_empty`=已开但等真实流量，不是故障；"
        "`off`=未开；`intentionally_off`=按零 token 决策故意关；"
        "`decision_pending`=等用户拍板；`broken`=配置开了但文件缺失。",
        "",
    ]
    if rep["metrics"]:
        lines += ["## 业务指标（非空序列）", ""] + [
            "- `%s` = %s" % (k, v) for k, v in rep["metrics"].items()
        ] + [""]
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description="自进化能力体检（只读）")
    ap.add_argument("--root", default=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                    help="服务根目录，含 config.yaml 和 data/")
    ap.add_argument("--base-url", default="http://127.0.0.1:8002",
                    help="指标端点根地址，默认本机 :8002")
    ap.add_argument("--format", choices=("markdown", "json"), default="markdown")
    args = ap.parse_args()
    rep = build_report(os.path.abspath(args.root), args.base_url)
    if args.format == "json":
        print(json.dumps(rep, ensure_ascii=False, indent=2))
    else:
        print(render_markdown(rep))


if __name__ == "__main__":
    main()
