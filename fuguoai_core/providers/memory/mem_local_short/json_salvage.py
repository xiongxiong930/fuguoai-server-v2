"""记忆 JSON 稳健修复：纯函数、零外部依赖，可独立单测。

解决两类 LLM 输出瑕疵（生产日志实证，2026-11-30）：

1. 被 max_tokens 截断的 JSON：尾部缺 `}` / `]`，或最后一项 key-value 不完整。
   旧 extract_json_data 只抠「第一个 { 到最后一个 }」，截尾没有 `}` 时
   整轮返回 ""，导致本轮记忆直接丢弃（日志：extract_json_data 无法解析记忆JSON）。
2. 行注释 // 修复误伤字符串内 URL：`"http://x"` 被无差别删成 `"http:`。
   改为字符串感知状态机，只在引号外删除注释。

设计约束：只做格式层面的低损修正，最终一律由 json.loads 裁判；
修复失败返回 ""，由调用方优雅降级（保留上一轮记忆），绝不抛异常、不改变语义。
"""

import json
import re


def strip_line_comments(s: str) -> str:
    """字符串感知地删除 // 行注释：只删引号外的，保留字符串内的 URL/路径。"""
    out = []
    i = 0
    n = len(s)
    in_str = False
    esc = False
    while i < n:
        ch = s[i]
        if in_str:
            out.append(ch)
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and s[i + 1] == "/":
            i += 2
            while i < n and s[i] not in "\r\n":
                i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def repair_json_string(s: str) -> str:
    """低损修复 LLM 常见 JSON 瑕疵（字符串感知，不误伤 URL）。"""
    t = s.lstrip("\ufeff")
    t = strip_line_comments(t)
    t = re.sub(r",\s*([\]}])", r"\1", t)
    t = re.sub(r"(?<=[\{\[,:\s])\s*'([^']*?)'\s*:", r'"\1":', t)
    t = re.sub(r":\s*'([^']*?)'\s*([,\}\]])", r':"\1"\2', t)
    return t.strip()


def _closing_for(frag: str):
    """返回补齐 frag 所需的闭合串（含未闭合字符串的引号）；括号错配返回 None。"""
    stack = []
    in_str = False
    esc = False
    for ch in frag:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append("}" if ch == "{" else "]")
        elif ch in "}]":
            if not stack or stack[-1] != ch:
                return None
            stack.pop()
    closing = ('"' if in_str else "") + "".join(reversed(stack))
    return closing


def salvage_truncated(s: str) -> str:
    """尝试修复被截断的 JSON，返回可严格解析的串；无法修复返回 ""。

    从字符串起点出发，逐个回退截断点，补齐缺失的闭合符（及未闭合字符串的引号），
    由 json.loads 裁判，取第一个成功且解析为 dict/list 的候选（保留最多内容）。
    记忆 JSON 上限约 2600 字符，O(n^2) 最坏仍在毫秒级，且只在常规解析失败时走。
    """
    if not s or not isinstance(s, str):
        return ""
    starts = [i for i in (s.find("{"), s.find("[")) if i != -1]
    if not starts:
        return ""
    sub = s[min(starts):]

    # 先直接试原文与修复版（可能只是尾随逗号/单引号等小瑕疵）
    for cand in (sub, repair_json_string(sub)):
        try:
            obj = json.loads(cand)
            if isinstance(obj, (dict, list)):
                return cand
        except Exception:
            pass

    # 截断修复：从后往前回退，保留尽可能多的内容
    for cut in range(len(sub), 0, -1):
        frag = sub[:cut]
        closing = _closing_for(frag)
        if closing is None:
            continue
        cand = repair_json_string(frag) + closing
        try:
            obj = json.loads(cand)
            if isinstance(obj, (dict, list)):
                return cand
        except Exception:
            continue
    return ""
