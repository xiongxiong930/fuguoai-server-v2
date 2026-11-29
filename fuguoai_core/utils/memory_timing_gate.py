"""记忆→感知时机门（11月范式·卡位B/原R3）：记忆反过来决定"此刻该不该开口"。

行业背景
--------
9 校综述的 HALO 诊断指出两条最弱通道："记忆→感知"（记忆反过来指导下一步该看什么/
听什么）与"行动→记忆"。我们之前只做了"记忆→回复内容"（召回注入 prompt），
**没有让记忆影响"此刻要不要主动开口"**。本模块补这一环。

它做什么
--------
在 proactive_engine 的护栏阶段，读该设备的家庭事实，对每条"主动候选"评估：
此刻提起这类话题是否合适。零 token 纯规则（关键词 + 时间 + 关系状态），输出：
  - allow     正常说
  - downrank  降低候选分数（敏感话题但不绝对禁止）
  - defer     推迟到合适时机（如勿扰刚过/时间太晚）
  - suppress  此刻不主动提（需用户本人问起才说）

设计原则（对齐"低负担陪伴"）
-----------------------------
  - **只挡主动，不挡问答**：用户自己问起时照常回答（本门只作用于主动触发）；
  - **不删不改事实**：只调候选分数/是否下发，家庭记忆原样保留；
  - **默认关**：`memory_timing_gate.enabled=false` 时恒 allow（零行为变化）；
  - **零 token**：纯本地规则，不调 LLM；异常全吞。

配置（config.yaml）
-------------------
  memory_timing_gate:
    enabled: false
    sensitive_categories: [health, loss, conflict]   # 这些类别的话题主动提及时降权
    sensitive_keywords: [离婚, 去世, 病, 癌, 住院, 隐私]  # 命中即 suppress
    downrank_factor: 0.3      # downrank 时候选分数乘子
    quiet_after_hour: 22      # 此时后 sensitive 话题 defer
    quiet_before_hour: 8
"""
from __future__ import annotations

import json
import os
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

_DEFAULT_SENSITIVE_KW = ("离婚", "去世", "走了", "病", "癌", "住院", "手术", "隐私", "抑郁")
_DEFAULT_SENSITIVE_CAT = ("health", "loss", "conflict")

_DIRNAME = "memory_timing_gate"
_AUDIT = "audit.jsonl"
_WRITE_LOCK = threading.Lock()


def _audit_path() -> str:
    """与 family_rag 同根：优先项目 data/ 目录，异常回退到相对路径。"""
    try:
        from fuguoai_core.utils.family_rag import _project_data_dir  # type: ignore
        root = _project_data_dir()
    except Exception:
        try:
            from fuguoai_config.config_loader import get_project_dir
            root = os.path.join(get_project_dir(), "data")
        except Exception:
            root = os.path.join("data")
    return os.path.join(root, _DIRNAME, _AUDIT)


def _append_audit(device_id: str, decision: str, reason: str, factor: float) -> bool:
    """append-only 决策审计；异常全吞，绝不阻塞主流程（零 token、O(1)）。"""
    try:
        row = {
            "ts": int(time.time()),
            "device_id": str(device_id or ""),
            "decision": str(decision),
            "reason": str(reason or "")[:80],
            "factor": float(factor),
        }
        p = _audit_path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with _WRITE_LOCK:
            with open(p, "a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        return True
    except Exception:
        return False


def audit_counts(device_id: str = "") -> Dict[str, int]:
    """只读审计计数：总判定次数 + 各决策分布。供体检 API / CLI 消费。"""
    out = {"total": 0, "allow": 0, "downrank": 0, "defer": 0, "suppress": 0}
    try:
        p = _audit_path()
        if not os.path.exists(p):
            return out
        with open(p, "r", encoding="utf-8", errors="replace") as f:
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
                out["total"] += 1
                d = ev.get("decision")
                if d in out:
                    out[d] += 1
    except Exception:
        pass
    return out


def _cfg(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    try:
        return (config or {}).get("memory_timing_gate", {}) or {}
    except Exception:
        return {}


def enabled(config: Optional[Dict[str, Any]]) -> bool:
    try:
        return bool(_cfg(config).get("enabled", False))
    except Exception:
        return False


def evaluate(config: Optional[Dict[str, Any]], device_id: str,
             reason: str, text: str = "", ts: int = 0) -> Tuple[str, float]:
    """评估一条主动候选在该设备此刻的时机决策。返回 (decision, score_factor)。

    decision ∈ allow / downrank / defer / suppress；factor 用于乘候选 score。

    规则优先级：关键词命中 suppress > 敏感类别+深夜 defer > 敏感类别 downrank > allow。
    只挡主动触发；用户问答不走这里。
    """
    def _finish(decision: str, factor: float) -> Tuple[str, float]:
        # 只在门开启时记审计（关闭时零行为变化、零 IO）；异常全吞。
        if enabled(config):
            _append_audit(device_id, decision, reason, factor)
        return decision, factor

    if not enabled(config):
        return "allow", 1.0
    try:
        cfg = _cfg(config)
        text = str(text or "")
        kws = tuple(cfg.get("sensitive_keywords", _DEFAULT_SENSITIVE_KW) or ())
        cats = tuple(cfg.get("sensitive_categories", _DEFAULT_SENSITIVE_CAT) or ())
        downrank = min(1.0, max(0.0, float(cfg.get("downrank_factor", 0.3))))

        # ① 命中敏感关键词 → suppress（无论哪类主动触发）
        if any(kw and str(kw) in text for kw in kws):
            return _finish("suppress", 0.0)

        # ② 家庭记忆触发 + 敏感类别 或 深夜 → downrank / defer
        if str(reason or "").startswith("family"):
            hour = time.localtime(ts or int(time.time())).tm_hour
            q_after = int(cfg.get("quiet_after_hour", 22))
            q_before = int(cfg.get("quiet_before_hour", 8))
            if hour >= q_after or hour < q_before:
                return _finish("defer", 0.0)
            try:
                from fuguoai_core.utils.family_rag import get_family_rag
                store = get_family_rag()
                facts = store.list_facts(device_id) if store is not None else []
            except Exception:
                facts = []
            if any(isinstance(f, dict) and str(f.get("category", "")) in cats for f in facts):
                return _finish("downrank", downrank)
        return _finish("allow", 1.0)
    except Exception:
        return "allow", 1.0
