"""语音参数自动落地安全护栏（零 token，默认关，人在回路）。

背景（2026-12-22 用户"配合loop修语音"第③步）：
  A/B 晋升 ab_promotion 只作用于 LLM overrides（temperature 等），与语音参数
  完全隔离；且 set_promoted_overrides 是全局内存级、无设备豁免。绝不能靠
  打开 auto_promote 来自动改语音参数——那会改 LLM 温度而非 TTS/VAD/RAG。

本模块提供一条**独立的语音参数通道**，与 LLM 晋升互不干扰：
  1. 白名单：只有下列语音参数允许被 loop 改，其余一律拒绝（尤其 LLM 参数）。
  2. 改幅上限：每个参数有 (min, max, max_step)，提案值超范围 clamp 到边界；
     单次相对当前值的改幅超过 max_step 则拒绝（防连跳）。
  3. 设备豁免：exempt_devices 名单内的设备永不接受自动落地。
  4. 独立语音判据：门槛高于 LLM 晋升——最少样本 + 卡顿/满意度改善幅度 +
     强负面率 veto；达标只产出"建议 + 审计"，**不自动生效**（人在回路）。
  5. 默认关（enabled=false）；关时所有 API 为 no-op，零行为变化。

设计约束：默认关；只写 data/voice_param_guard/audit.jsonl，不碰 config 真值源、
不改 A/B 晋升；全部异常吞，任何故障不影响主链路。
"""
from __future__ import annotations

import json
import os
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

_LOCK = threading.Lock()
_DIRNAME = "voice_param_guard"
_AUDIT = "audit.jsonl"

# 语音参数白名单：param -> (min, max, max_step)
#   tts_segment_min_chars / first_sentence_min_chars：TTS 分句（卡顿根因旋钮）
#   FamilyRAG.min_score：知识库命中阈值（答非所问）
#   vad_silence_sec：开口静默窗（如运行时支持）
# 注意：这里绝不含 temperature / model / LLM 任何参数。
WHITELIST: Dict[str, Tuple[float, float, float]] = {
    "tts_segment_min_chars": (10.0, 60.0, 10.0),
    "first_sentence_min_chars": (1.0, 20.0, 5.0),
    "min_score": (0.0, 0.7, 0.1),
    "vad_silence_sec": (0.5, 3.0, 0.5),
}


def _cfg(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    try:
        from fuguoai_core.utils import config_holder
        return (config if config is not None else config_holder.get_config()).get("voice_param_guard") or {}
    except Exception:
        return (config or {}).get("voice_param_guard") or {}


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
        d = _dir()
        os.makedirs(d, exist_ok=True)
        ev = dict(event)
        ev.setdefault("ts", int(time.time()))
        with open(_audit_path(), "a", encoding="utf-8") as f:
            f.write(json.dumps(ev, ensure_ascii=False) + "\n")
        return True
    except Exception:
        return False


def exempt_devices(config: Optional[Dict[str, Any]] = None) -> set:
    try:
        return {str(x) for x in (_cfg(config).get("exempt_devices") or [])}
    except Exception:
        return set()


def clamp_value(param: str, value: Any) -> Optional[float]:
    """白名单参数值钳到 (min,max)；参数不在白名单返回 None。"""
    bounds = WHITELIST.get(param)
    if bounds is None:
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    lo, hi, _step = bounds
    return max(lo, min(hi, v))


def sanitize(config: Optional[Dict[str, Any]], overrides: Dict[str, Any],
             device_id: str = "", current: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """把提案 overrides 清洗成安全的语音参数落地集。

    - 白名单外参数一律丢弃（含 LLM 参数）
    - 值钳到 (min,max)
    - 单次改幅超过 max_step 的参数丢弃（防连跳）
    - 豁免设备返回空
    - 默认关返回空
    返回清洗后的 {param: value}；不修改任何输入。
    """
    if not enabled(config):
        return {}
    if device_id and device_id in exempt_devices(config):
        return {}
    out: Dict[str, Any] = {}
    current = current or {}
    try:
        for param, raw in (overrides or {}).items():
            if param not in WHITELIST:
                continue
            val = clamp_value(param, raw)
            if val is None:
                continue
            lo, hi, step = WHITELIST[param]
            if param in current:
                try:
                    cur = float(current[param])
                    if abs(val - cur) > step:
                        continue
                except (TypeError, ValueError):
                    pass
            out[param] = val
    except Exception:
        return {}
    return out


def write_instance_attrs(instances: Dict[str, Any], safe: Dict[str, Any],
                         config: Optional[Dict[str, Any]] = None,
                         device_id: str = "") -> List[str]:
    """把已清洗的安全参数原地写入连接层传入的实例（下一轮生效，不重连）。

    这是显式的落地动作：由人确认建议后、在连接上下文调用。模块本身不自动
    触发它（默认关 + 人在回路）。instances 支持键：tts、family_rag。
    只写白名单属性、只写已存在属性、豁免设备拒绝；全程吞异常并审计。
    """
    if not enabled(config) or not safe:
        return []
    if device_id and device_id in exempt_devices(config):
        return []
    applied: List[str] = []
    try:
        tts = instances.get("tts")
        if tts is not None:
            for param in ("tts_segment_min_chars", "first_sentence_min_chars"):
                if param in safe and hasattr(tts, param):
                    try:
                        setattr(tts, param, int(safe[param]))
                        applied.append(param)
                    except Exception:
                        pass
        rag = instances.get("family_rag")
        if rag is not None and "min_score" in safe and hasattr(rag, "min_score"):
            try:
                setattr(rag, "min_score", float(safe["min_score"]))
                applied.append("min_score")
            except Exception:
                pass
    except Exception:
        pass
    if applied:
        _append({"action": "applied", "params": applied, "device_id": str(device_id or "")})
    return applied


def check_and_propose(config: Optional[Dict[str, Any]], param: str, proposed_value: Any,
                      current_value: Any, stats: Dict[str, Any],
                      device_id: str = "") -> Optional[Dict[str, Any]]:
    """独立语音判据：门槛达标才产出"建议"（不自动生效，人在回路）。

    stats 需含：samples(样本数)、gap_before/gap_after(卡顿秒) 或
    satisfaction_before/after、hard_neg_rate(强负面率)。
    门槛（高于 LLM 晋升）：默认 min_samples>=30、gap 改善>=0.5s 或
    满意度改善>=0.3、hard_neg_rate<=0.2。达标返回建议 dict 并写审计；否则 None。
    """
    if not enabled(config):
        return None
    if device_id and device_id in exempt_devices(config):
        return None
    try:
        if param not in WHITELIST:
            return None
        val = clamp_value(param, proposed_value)
        if val is None:
            return None
        c = _cfg(config)
        min_samples = int(c.get("min_samples", 30))
        min_gap_gain = float(c.get("min_gap_gain", 0.5))
        min_sat_gain = float(c.get("min_sat_gain", 0.3))
        max_neg = float(c.get("max_hard_neg_rate", 0.2))

        samples = int(stats.get("samples", 0) or 0)
        if samples < min_samples:
            return None
        neg = float(stats.get("hard_neg_rate", 1.0) or 1.0)
        if neg > max_neg:
            return None

        gap_before = stats.get("gap_before")
        gap_after = stats.get("gap_after")
        sat_before = stats.get("satisfaction_before")
        sat_after = stats.get("satisfaction_after")
        gap_gain = 0.0
        sat_gain = 0.0
        if gap_before is not None and gap_after is not None:
            gap_gain = float(gap_before) - float(gap_after)
        if sat_before is not None and sat_after is not None:
            sat_gain = float(sat_after) - float(sat_before)
        if gap_gain < min_gap_gain and sat_gain < min_sat_gain:
            return None

        rec = {
            "action": "proposed", "param": param,
            "current_value": current_value, "proposed_value": val,
            "samples": samples, "gap_gain": round(gap_gain, 4),
            "sat_gain": round(sat_gain, 4), "hard_neg_rate": round(neg, 4),
            "device_id": str(device_id or ""), "status": "proposed_pending_human",
        }
        _append(rec)
        return rec
    except Exception:
        return None


def snapshot(config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """只读快照：供自进化体检工具/端点展示。"""
    out: Dict[str, Any] = {"enabled": enabled(config), "whitelist": sorted(WHITELIST),
                           "exempt_devices": len(exempt_devices(config)),
                           "proposals": 0, "applied": 0}
    try:
        if os.path.exists(_audit_path()):
            for line in open(_audit_path(), "r", encoding="utf-8", errors="replace"):
                try:
                    a = json.loads(line).get("action")
                    if a == "proposed":
                        out["proposals"] += 1
                    elif a == "applied":
                        out["applied"] += 1
                except Exception:
                    pass
    except Exception:
        pass
    return out
