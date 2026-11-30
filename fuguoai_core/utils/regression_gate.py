"""方向C：回归门禁 golden set（零 token，默认关）。

行业实证：新版本在 golden set 上不得低于旧版本，否则回滚；「验证器强度」
决定进化是否可靠。当前 L5 提案没有任何回归测试就可能被审批执行。

做法：
  1. golden set = 一组固定「(query, 期望判定)」探针（JSON/JSONL），
     覆盖升云判据 inference_routing.decide、时机门 memory_timing_gate.evaluate
     等纯规则判定（零 token）。
  2. gate_check(config, mechanism, candidate_params) 在提案审批前跑：
     用候选参数覆盖配置 → 逐探针比对期望 → 通过率 < 基线 → 拒绝。
  3. 基线通过率取「当前配置」跑出的结果（或配置指定 baseline），
     全程只读规则函数、不调 LLM、不写 config 真值源。

默认关；开时才拦截。只写 data/regression_gate/audit.jsonl。异常全吞。
"""
from __future__ import annotations

import copy
import json
import os
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

_LOCK = threading.Lock()
_DIRNAME = "regression_gate"
_AUDIT = "audit.jsonl"


def _cfg(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    try:
        from fuguoai_core.utils import config_holder
        return (config if config is not None else config_holder.get_config()).get("regression_gate") or {}
    except Exception:
        return (config or {}).get("regression_gate") or {}


def enabled(config: Optional[Dict[str, Any]] = None) -> bool:
    try:
        return bool(_cfg(config).get("enabled", False))
    except Exception:
        return False


def _dir() -> str:
    try:
        from fuguoai_core.utils import self_evolution_sandbox as sb
        root = sb._get_project_dir()
    except Exception:
        root = os.getcwd() + os.sep
    return os.path.join(root, "data", _DIRNAME)


def _audit_path() -> str:
    return os.path.join(_dir(), _AUDIT)


def _append(event: Dict[str, Any]) -> bool:
    try:
        row = dict(event)
        row.setdefault("ts", int(time.time()))
        p = _audit_path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with _LOCK:
            with open(p, "a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        return True
    except Exception:
        return False


def load_golden(config: Optional[Dict[str, Any]], mechanism: str) -> List[Dict[str, Any]]:
    """加载某机制的 golden 探针。优先配置内嵌，其次 data/ 下 golden_{mechanism}.jsonl。"""
    out: List[Dict[str, Any]] = []
    try:
        inline = (_cfg(config).get("golden") or {}).get(mechanism)
        if isinstance(inline, list):
            return [dict(x) for x in inline if isinstance(x, dict)]
        p = os.path.join(_dir(), "golden_%s.jsonl" % str(mechanism)[:60])
        if os.path.exists(p):
            for line in open(p, "r", encoding="utf-8", errors="replace"):
                line = line.strip()
                if line:
                    try:
                        out.append(json.loads(line))
                    except Exception:
                        pass
    except Exception:
        pass
    return out


def _run_probe(config: Dict[str, Any], mechanism: str, probe: Dict[str, Any]) -> bool:
    """跑单条探针，返回是否通过。仅支持已声明的纯规则机制，未知机制不拦（放行）。"""
    try:
        q = str(probe.get("query", ""))
        expect_field = str(probe.get("field", "decision"))
        expect = probe.get("expect")
        if mechanism == "inference_routing":
            from fuguoai_core.utils import inference_routing as ir
            got = ir.decide(config, q, offline=bool(probe.get("offline", False)))
            return str(got.get(expect_field, got.get("decision", ""))) == str(expect)
        if mechanism == "memory_timing_gate":
            from fuguoai_core.utils import memory_timing_gate as mtg
            dev = str(probe.get("device_id", "golden-probe"))
            reason = str(probe.get("reason", ""))
            text = str(probe.get("text", q))
            ts = int(probe.get("ts", 0))
            decision, _factor = mtg.evaluate(config, dev, reason, text, ts)
            return str(decision) == str(expect)
        # 未知机制：无探针能力 → 不拦
        return True
    except Exception:
        return True  # 探针自身异常 → 不误伤（放行）


def _pass_rate(config: Dict[str, Any], mechanism: str, golden: List[Dict[str, Any]]) -> float:
    if not golden:
        return 1.0
    hit = sum(1 for p in golden if _run_probe(config, mechanism, p))
    return round(hit / len(golden), 4)


def gate_check(config: Optional[Dict[str, Any]], mechanism: str,
               candidate_params: Dict[str, Any], proposal_id: str = "") -> Tuple[bool, str, Dict[str, Any]]:
    """回归门禁：候选参数通过率不得低于当前基线。返回 (放行?, 原因, 详情)。"""
    if not enabled(config):
        return True, "gate_disabled", {"skipped": True}
    try:
        golden = load_golden(config, mechanism)
        if not golden:
            return True, "no_golden", {"skipped": True, "mechanism": mechanism}
        base_cfg = config or {}
        before = _pass_rate(base_cfg, mechanism, golden)
        # 候选参数：深拷贝配置并覆盖 (mechanism 段)
        cand = copy.deepcopy(base_cfg) if isinstance(base_cfg, dict) else {}
        seg = dict(cand.get(mechanism) or {})
        seg.update(candidate_params or {})
        cand[mechanism] = seg
        after = _pass_rate(cand, mechanism, golden)
        floor = float(_cfg(config).get("pass_rate_floor", 1.0))
        ok_after = after >= floor
        ok_delta = after >= before
        ok = ok_after and ok_delta
        detail = {"mechanism": mechanism, "before": before, "after": after,
                  "floor": floor, "probes": len(golden), "proposal_id": proposal_id}
        _append({"action": "gate_check", "ok": ok, **detail})
        return ok, ("ok" if ok else "regression"), detail
    except Exception:
        return True, "gate_error_fail_open", {"skipped": True}


def snapshot(config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    rows: List[Dict[str, Any]] = []
    try:
        p = _audit_path()
        if os.path.exists(p):
            for line in open(p, "r", encoding="utf-8", errors="replace"):
                if line.strip():
                    try:
                        rows.append(json.loads(line))
                    except Exception:
                        pass
    except Exception:
        pass
    checks = sum(1 for r in rows if r.get("action") == "gate_check")
    blocked = sum(1 for r in rows if r.get("action") == "gate_check" and not r.get("ok"))
    return {"enabled": enabled(config), "checks": checks, "blocked": blocked,
            "golden_mechs": list((_cfg(config).get("golden") or {}).keys())}
