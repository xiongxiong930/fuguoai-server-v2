# -*- coding: utf-8 -*-
"""假前提拒答防御层（回答可信度，2026-12-15）。

问题
----
用户常用"预设事实"的问法套话："你是不是答应过我……""还记得上次……吗"
"听说你……"。LLM 有顺着用户前提回答的倾向（sycophancy），会把没发生过
的事认下来；在儿童陪伴 / 家庭记忆场景尤其容易凭空编造事实。

做法（刻意保守）
----------------
不逐句检测"这句话是不是假前提"——纯规则做不到可靠、误伤率高。
改为在 system prompt 末尾追加一段通用防御指令，让 LLM 自己按记忆核实：
  - 零额外 LLM 调用、零 token 增量成本（仅 system prompt 变长，命中前缀缓存）；
  - 默认关：``false_premise_guard.enabled=false`` 时原样返回；
  - fail-soft：配置异常 / prompt 为空都返回原值，绝不炸对话链路；
  - 不碰放行、不改记忆、不写库，纯字符串追加，可一键回滚。
"""
from __future__ import annotations

from typing import Any, Dict, Optional

TAG = __name__

_MARK = "【事实前提核验】"

_DEFENSE_SUFFIX = (
    "\n\n【事实前提核验】"
    "当用户话语里带有对过往事实的预设（例如“你是不是说过/做过……”“还记得那次……吗”"
    "“听说你……”），不要直接承认或顺着复述。"
    "只有当前对话或记忆里确实有依据时才确认；"
    "没有依据就先温和地表示不确定或反问澄清，再继续回答。"
)


def enabled(config: Optional[Dict[str, Any]]) -> bool:
    """默认关闭；显式配置 false_premise_guard.enabled=true 才生效。"""
    try:
        return bool((config or {}).get("false_premise_guard", {}).get("enabled", False))
    except Exception:
        return False


def apply(config: Optional[Dict[str, Any]], prompt: Optional[str]) -> Optional[str]:
    """按开关在 system prompt 末尾追加防御指令；默认关或异常时原样返回。"""
    if not enabled(config):
        return prompt
    try:
        text = str(prompt or "")
        if not text or _MARK in text:  # 空 prompt 不追加；幂等，避免重复叠加
            return prompt
        return text + _DEFENSE_SUFFIX
    except Exception:
        return prompt
