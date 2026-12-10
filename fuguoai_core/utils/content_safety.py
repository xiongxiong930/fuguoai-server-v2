"""合同 7.2 / 附件一 / 附件三：内容安全 + AI 生成内容标识。

设计约束（与 compliance.py 同范式）：
- **默认关闭、零 token**：总门控 ``Compliance.enabled`` 且 ``Compliance.content_safety.enabled``
  同时为真才生效；纯本地规则（关键词 + 正则），不调用任何 LLM。
- **fail-soft**：模块自身异常绝不阻断主对话链，调用方无需 try。
- **不硬编码敏感词表**：违法违规/敏感关键词与正则由配置注入（``block_keywords`` /
  ``block_patterns``），避免误伤与口径漂移；空表 = 只记审计不拦截。
- **隐私**：审计只记命中类别、文本长度与 sha1 前缀，不记原文。
- **标识**：AI 生成内容显式标识由 ``ai_label_text`` 配置，默认只在整轮首句播报一次。

接入点（connection.py.chat）：
- 输入侧：``chat(depth==0)`` 入口，命中违规则把 query 替换为拒答话术；
- 输出侧：LLM 文本送 TTS 前，命中违规则替换为拒答话术，首句前置 AI 标识。
"""

import hashlib
import re
import threading
from typing import NamedTuple, Optional, Tuple

from fuguoai_config.logger import setup_logging

from fuguoai_core.utils.compliance import get_compliance, record_audit

TAG = __name__
logger = setup_logging()

_AUDIT_CATEGORY = "content"


class CheckResult(NamedTuple):
    action: str          # "allow" | "block"
    matched: str         # 命中类别，逗号分隔；无命中为空
    reason: str          # "keyword" | "pattern" | ""


def _digest(text: str) -> str:
    return hashlib.sha1((text or "").encode("utf-8", errors="replace")).hexdigest()[:12]


class ContentSafetyConfig:
    """从 ``Compliance.content_safety`` 读开关与词表；支持运行时热更新。"""

    def __init__(self, config):
        self._raw = {}
        self.hot_update(config)

    def hot_update(self, config):
        root = (config.get("Compliance", {}) or {}) if isinstance(config, dict) else {}
        cs = (root.get("content_safety", {}) or {}) if isinstance(root, dict) else {}
        self._raw = cs
        self.global_enabled = bool(root.get("enabled", False))
        self.enabled = bool(cs.get("enabled", False))
        self.input_filter_enabled = bool(cs.get("input_filter_enabled", True))
        self.output_filter_enabled = bool(cs.get("output_filter_enabled", True))
        self.ai_label_enabled = bool(cs.get("ai_label_enabled", False))
        self.ai_label_text = str(cs.get("ai_label_text") or "以上内容由AI生成。")
        self.refusal_response = str(
            cs.get("refusal_response") or "抱歉，我无法回答这个问题，我们聊点别的吧。"
        )
        self.audit_category = str(cs.get("audit_category") or _AUDIT_CATEGORY)
        self.block_keywords = [
            str(k).strip() for k in (cs.get("block_keywords") or []) if str(k).strip()
        ]
        self._patterns = []
        for p in (cs.get("block_patterns") or []):
            try:
                self._patterns.append(re.compile(str(p)))
            except re.error:
                logger.bind(tag=TAG).warning(f"内容安全正则无效，已跳过: {p}")

    @property
    def active(self) -> bool:
        """总开关 ∩ 本模块开关。默认关。"""
        return self.global_enabled and self.enabled

    def snapshot(self) -> dict:
        return {
            "enabled": self.enabled,
            "global_enabled": self.global_enabled,
            "active": self.active,
            "input_filter_enabled": self.input_filter_enabled,
            "output_filter_enabled": self.output_filter_enabled,
            "ai_label_enabled": self.ai_label_enabled,
            "block_keyword_count": len(self.block_keywords),
            "block_pattern_count": len(self._patterns),
        }


class ContentSafetyGuard:
    """内容安全门面：检测 / 拒答 / 标识 / 审计，全部 fail-soft。"""

    def __init__(self, config=None):
        self.config = ContentSafetyConfig(config or {})

    def reload(self, config=None):
        if isinstance(config, dict):
            self.config.hot_update(config)
        else:
            self.config.hot_update(_global_config())
        return self

    def _match(self, text: str) -> CheckResult:
        s = str(text or "")
        for kw in self.config.block_keywords:
            if kw in s:
                return CheckResult("block", kw, "keyword")
        for pat in self.config._patterns:
            if pat.search(s):
                return CheckResult("block", pat.pattern, "pattern")
        return CheckResult("allow", "", "")

    def _audit(self, direction: str, text: str, matched: str, result: str, device_id=""):
        try:
            record_audit(
                "content_safety_check",
                actor=device_id or None,
                detail={
                    "direction": direction,
                    "matched": matched,
                    "len": len(str(text or "")),
                    "sha1": _digest(text),
                },
                result=result,
                category=self.config.audit_category,
            )
        except Exception:
            pass

    def check_input(self, text: str, device_id="") -> CheckResult:
        """输入侧检测。未启用或输入过滤关闭 → allow。"""
        try:
            cfg = self.config
            if not cfg.active or not cfg.input_filter_enabled:
                return CheckResult("allow", "", "")
            r = self._match(text)
            self._audit(
                "input", text, r.reason,
                "block" if r.action == "block" else "allow", device_id,
            )
            return r
        except Exception as e:
            logger.bind(tag=TAG).warning(f"内容安全输入检测降级(放行): {e}")
            return CheckResult("allow", "", "")

    def sanitize_input(self, text: str, device_id="") -> Tuple[str, bool]:
        """便捷入口：命中违规则返回 (拒答话术, True)，否则 (原文, False)。"""
        r = self.check_input(text, device_id)
        if r.action == "block":
            return self.config.refusal_response, True
        return text, False

    def check_output(self, text: str, device_id="") -> Tuple[str, bool]:
        """输出侧检测。命中违规则返回 (拒答话术, True)，否则 (原文, False)。"""
        try:
            cfg = self.config
            if not cfg.active or not cfg.output_filter_enabled:
                return text, False
            r = self._match(text)
            if r.action == "block":
                self._audit("output", text, r.reason, "block", device_id)
                return cfg.refusal_response, True
            self._audit("output", text, "", "allow", device_id)
            return text, False
        except Exception as e:
            logger.bind(tag=TAG).warning(f"内容安全输出检测降级(放行): {e}")
            return text, False

    def should_mark_ai(self) -> bool:
        return self.config.active and self.config.ai_label_enabled

    def mark_ai_generated(self, text: str, device_id="") -> str:
        """前置 AI 生成显式标识；未启用返回原文。"""
        try:
            if not self.should_mark_ai():
                return text
            label = self.config.ai_label_text
            self._audit("ai_label", text, "", "marked", device_id)
            return f"{label}{text}" if text else label
        except Exception as e:
            logger.bind(tag=TAG).warning(f"AI 标识降级(不加标识): {e}")
            return text


def apply_output_guard(guard: ContentSafetyGuard, text: str, state: dict,
                       device_id="") -> str:
    """输出侧整轮编排（拦截吞分片 + AI 标识首句一次），纯函数、零框架依赖。

    ``state`` 为可变的整轮状态 dict，需含 ``output_blocked`` / ``ai_label_done``
    两个键；connection helper 负责把实例标志映射进来/写回。默认关时原样返回。
    """
    if not text:
        return text
    try:
        if state.get("output_blocked"):
            return ""
        out, blocked = guard.check_output(text, device_id)
        if blocked:
            state["output_blocked"] = True
            return out
        if guard.should_mark_ai() and not state.get("ai_label_done"):
            out = guard.mark_ai_generated(out, device_id)
            state["ai_label_done"] = True
        return out
    except Exception as e:
        logger.bind(tag=TAG).warning(f"输出侧合规编排降级(放行): {e}")
        return text


def new_turn_state() -> dict:
    """整轮状态初值（chat depth==0 复位用）。"""
    return {"output_blocked": False, "ai_label_done": False}


# ----------------------------------------------------------------------
# 进程级单例（与 compliance.py 同范式）
# ----------------------------------------------------------------------
_guard = None
_guard_lock = threading.Lock()


def _global_config():
    try:
        from fuguoai_core.utils.config_holder import get_config
        return get_config() or {}
    except Exception:
        return {}


def get_content_safety(config=None) -> ContentSafetyGuard:
    """进程级单例；传 dict 时热更新，不传则首次用全局配置。"""
    global _guard
    if _guard is None:
        with _guard_lock:
            if _guard is None:
                _guard = ContentSafetyGuard(config if isinstance(config, dict) else _global_config())
    elif isinstance(config, dict):
        _guard.reload(config)
    return _guard


def reset_content_safety():
    """仅供测试重置单例。"""
    global _guard
    with _guard_lock:
        _guard = None
