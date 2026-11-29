"""本地/云端升云判据（11-24 对标 · 潮玩/商务礼交付层）：按信号决定该在哪算。

为什么需要
----------
行业从"全上云"分叉成"本地扛闲聊、复杂才升云"：METAPEX GENiEX 本地闲聊+云端复杂题，
商务礼场景客户不会为你的服务器配网（必须离线可用）。判据是这套分工的中枢：
  - 纯规则、零 token（判定本身不调模型）；
  - 输出 decision(local/cloud) + reason + 可转话术的 explanation；
  - **只决策不执行**——绝不改 selected_module / 实际路由，采纳是集成方的事（守先别固）。

判据优先级（命中即返回，越靠前越强）
-------------------------------------
  1. 明确要求离线 / 无网 / 隐私内容 → local（商务礼隐性刚需 + 隐私不出域）
  2. 超长输入 / 复杂推理词 / 明确要求"深入想" → cloud
  3. 需要外部工具/实时信息（天气/导航/订票/新闻/翻译）→ cloud（本地无连接器）
  4. 短闲聊/家庭日常/情绪对话 → local
  5. 拿不准 → config 的 default_decision（默认 local，省成本）

配置（config.yaml）
-------------------
  inference_routing:
    enabled: false            # 默认关（只决策不执行）
    default_decision: local   # local / cloud
    local_max_chars: 40       # 超过此长度视为复杂
    cloud_keywords: [深入, 详细分析, 为什么, 推理, 对比, 计算]
    tool_keywords: [天气, 导航, 订票, 新闻, 翻译, 汇率, 快递]
    privacy_keywords: [隐私, 密码, 身份证, 银行卡, 病历]
    local_only_keywords: [离线, 没网, 断网, 本地]
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

_DEFAULT_CLOUD = ("深入", "详细分析", "推理", "对比", "计算", "一步步")
_DEFAULT_TOOL = ("天气", "导航", "怎么走", "订票", "新闻", "翻译", "汇率", "快递", "股价")
_DEFAULT_PRIVACY = ("隐私", "密码", "身份证", "银行卡", "病历", "病历")
_DEFAULT_LOCAL_ONLY = ("离线", "没网", "断网", "本地模式", "不要联网")


def _cfg(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    try:
        return (config or {}).get("inference_routing", {}) or {}
    except Exception:
        return {}


def enabled(config: Optional[Dict[str, Any]]) -> bool:
    try:
        return bool(_cfg(config).get("enabled", False))
    except Exception:
        return False


def _hit(q: str, words) -> Optional[str]:
    for w in (words or ()):
        if w and str(w) in q:
            return str(w)
    return None


def decide(config: Optional[Dict[str, Any]], query: str,
           offline: bool = False) -> Dict[str, Any]:
    """返回升云决策。默认关时返回 decision=local/reason=disabled（零行为变化）。

    返回值不含任何执行动作，集成方据此自行决定是否切换 LLM provider。
    """
    out = {"decision": "local", "reason": "", "explanation": "", "enabled": enabled(config)}
    if not out["enabled"]:
        out["reason"] = "disabled"
        out["explanation"] = "判据未启用，维持现状"
        return out
    try:
        cfg = _cfg(config)
        q = str(query or "").strip()
        default = str(cfg.get("default_decision", "local")).lower()
        if default not in ("local", "cloud"):
            default = "local"

        # ① 离线/隐私 → 强制本地（优先级最高）
        kw = _hit(q, cfg.get("local_only_keywords", _DEFAULT_LOCAL_ONLY))
        if offline or kw:
            out.update(decision="local", reason="offline_or_local_only",
                       explanation="离线/隐私场景，本地处理不联网")
            return out
        kw = _hit(q, cfg.get("privacy_keywords", _DEFAULT_PRIVACY))
        if kw:
            out.update(decision="local", reason="privacy",
                       explanation=f"命中隐私词「{kw}」，留本地不出域")
            return out

        # ② 需要外部工具/实时 → 云（本地无连接器）
        kw = _hit(q, cfg.get("tool_keywords", _DEFAULT_TOOL))
        if kw:
            out.update(decision="cloud", reason="needs_tool",
                       explanation=f"「{kw}」需实时信息/外部连接器，本地无，升云")
            return out

        # ③ 复杂推理/长文本 → 云
        kw = _hit(q, cfg.get("cloud_keywords", _DEFAULT_CLOUD))
        max_chars = int(cfg.get("local_max_chars", 40))
        if kw or len(q) > max_chars:
            reason = "deep_reasoning" if kw else "long_input"
            out.update(decision="cloud", reason=reason,
                       explanation=f"{'需深度推理' if kw else f'输入超{ max_chars }字'}，升云求质量")
            return out

        # ④ 默认本地
        out.update(decision=default, reason="default",
                   explanation="常规对话，本地处理省成本")
        return out
    except Exception:
        out.update(decision="local", reason="error_fallback_local",
                   explanation="判据异常，保守走本地")
        return out
