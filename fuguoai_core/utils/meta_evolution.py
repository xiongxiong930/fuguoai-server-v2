"""元进化（L5 的 L5）：让规则本身进入进化——可审计、可提案、不落地。

为什么
------
现在 L5 沙盒能改的是"机制参数"（如 family_rag.min_score），但**规则本身**
（boundaries 边界、时机门敏感词、否决阈值）是人写死的静态配置，从不接受
审视。元进化补这一层：记录每条规则的使用情况，发现"零命中/无效"规则时
生成 meta 提案（复用沙盒 propose 的审计链），仍要人批准，绝不自动改。

做什么（全零 token、默认关、纯观测）
------------------------------------
1. observe_rule()：记录一条规则被评估/命中（append-only jsonl）；
2. audit_rules()：汇总每条规则的使用次数/命中次数/命中率/最后使用时间；
3. propose_stale_rules()：对"长期零命中"的规则生成 meta 提案（走沙盒 propose
   的审计通道，status=proposed，不落地）；
4. snapshot()：供体检消费。

设计纪律
--------
  - 默认关：需 self_evolution_sandbox.enabled=true 才工作；
  - 只提案不落地：meta 提案走 __sb.propose，永不直接改配置；
  - 全审计：append-only，异常全吞；
  - 零 token：纯本地读写。
"""
from __future__ import annotations

import json
import os
import threading
import time
from typing import Any, Dict, List, Optional

from fuguoai_core.utils import self_evolution_sandbox as _sb

_DIRNAME = "self_evolution_sandbox"
_RULE_USAGE = "rule_usage.jsonl"
_WRITE_LOCK = threading.Lock()


def _usage_path() -> str:
    return os.path.join(_sb._get_project_dir(), "data", _DIRNAME, _RULE_USAGE)


def observe_rule(mechanism: str, rule: str, hit: bool = False,
                 device_id: str = "") -> bool:
    """记一条规则评估/命中；异常全吞。零 token、O(1)。"""
    try:
        row = {
            "ts": int(time.time()),
            "mechanism": str(mechanism)[:80],
            "rule": str(rule)[:120],
            "hit": bool(hit),
            "device_id": str(device_id or "")[:80],
        }
        p = _usage_path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with _WRITE_LOCK:
            with open(p, "a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        return True
    except Exception:
        return False


def audit_rules(min_ts: int = 0) -> List[Dict[str, Any]]:
    """汇总每条规则的 使用/命中/命中率/最后使用。按 rule 聚合，异常返回 []。"""
    agg: Dict[str, Dict[str, Any]] = {}
    try:
        p = _usage_path()
        if not os.path.exists(p):
            return []
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except Exception:
                    continue
                if int(ev.get("ts", 0)) < min_ts:
                    continue
                key = str(ev.get("mechanism", "")) + "|" + str(ev.get("rule", ""))
                r = agg.setdefault(key, {
                    "mechanism": ev.get("mechanism", ""), "rule": ev.get("rule", ""),
                    "evals": 0, "hits": 0, "last_ts": 0,
                })
                r["evals"] += 1
                r["hits"] += 1 if ev.get("hit") else 0
                r["last_ts"] = max(r["last_ts"], int(ev.get("ts", 0)))
        out = []
        for r in agg.values():
            r["hit_rate"] = round(r["hits"] / r["evals"], 3) if r["evals"] else 0.0
            r["stale"] = r["evals"] >= 5 and r["hits"] == 0
            out.append(r)
        return sorted(out, key=lambda x: x["evals"], reverse=True)
    except Exception:
        return []


def propose_stale_rules(config: Optional[Dict[str, Any]], device_id: str = "",
                        max_proposals: int = 3) -> List[Dict[str, Any]]:
    """对"评估≥5次但从无命中"的规则生成 meta 提案（走沙盒 propose，不落地）。

    提案复用 boundaries 里已声明的 (mechanism,param)，把疑似失效规则作为
    reason 附带，供人审批；无声明边界的规则只记审计不提案（不越权）。
    """
    if not _sb.enabled(config):
        return []
    out: List[Dict[str, Any]] = []
    try:
        cfg = _sb._cfg(config)
        for r in audit_rules():
            if not r.get("stale") or len(out) >= max_proposals:
                continue
            mech = r["mechanism"]
            # 只对该机制有声明边界的 param 提案，避免越权改未声明规则
            declared = ((cfg.get("boundaries") or {}).get(mech) or {})
            if not isinstance(declared, dict) or not declared:
                _sb._append_audit({
                    "action": "meta_stale_observed", "mechanism": mech,
                    "rule": r["rule"], "note": "no_declared_boundary_no_proposal",
                })
                continue
            param = sorted(declared.keys())[0]
            b = declared[param]
            # 提案值 = 边界中点（保守），before 用 None（人审批时填当前值）
            lo = float(b.get("min", 0)) if isinstance(b, dict) else 0.0
            hi = float(b.get("max", 1)) if isinstance(b, dict) else 1.0
            mid = round((lo + hi) / 2, 4)
            prop = _sb.propose(
                config, device_id, mech, param, mid, before_value=None,
                reason=f"meta: 规则「{r['rule']}」评估{r['evals']}次零命中，建议复核",
                source="meta_evolution",
            )
            if prop:
                out.append(prop)
    except Exception:
        pass
    return out


def snapshot(config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """只读快照：规则数/失效规则数/最近规则。供体检消费。"""
    rules = audit_rules()
    stale = [r for r in rules if r.get("stale")]
    return {
        "enabled": bool(config and _sb.enabled(config)),
        "rules_tracked": len(rules),
        "stale_rules": len(stale),
        "recent": rules[:10],
    }
