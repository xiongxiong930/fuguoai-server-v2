"""think 标签剥离状态机单测：修同 chunk 完整 <think>...</think> 吞内容 bug。

import strip_think_chunk 纯函数（openai.py 顶层依赖 httpx/openai，若缺失则
直接读源码 exec 提取函数，保证无第三方依赖也能测）。
"""
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

try:
    from fuguoai_core.providers.llm.openai.openai import strip_think_chunk
except Exception:
    # 降级：从源码抽函数体 exec，不依赖第三方
    src = open(os.path.join(ROOT, "fuguoai_core/providers/llm/openai/openai.py"), encoding="utf-8").read()
    m = re.search(r"(def strip_think_chunk\(.*?\n)(?=\nclass LLMProvider)", src, re.S)
    ns = {}
    exec(m.group(1), ns)
    strip_think_chunk = ns["strip_think_chunk"]


def check(name, cond, detail=""):
    if cond:
        print(f"  PASS {name}")
    else:
        print(f"  FAIL {name} {detail}")
        raise AssertionError(name)


def stream(chunks):
    """模拟 response() 跨 chunk 递推，返回最终可见文本。"""
    active = True
    out = []
    for c in chunks:
        visible, active = strip_think_chunk(c, active)
        if visible:
            out.append(visible)
    return "".join(out)


def main():
    print("== 单 chunk 场景 ==")
    v, a = strip_think_chunk('<think>想想</think>{"a":1}', True)
    check("同chunk完整think→正文保留", v == '{"a":1}' and a is True, f"got v={v!r} a={a}")
    v, a = strip_think_chunk('前文<think>隐藏</think>后文', True)
    check("同chunk前后正文都保留", v == '前文后文' and a is True, f"got {v!r}")
    v, a = strip_think_chunk('<think>只有思考', True)
    check("只有<think>→静默", v == '' and a is False, f"got {v!r} a={a}")
    v, a = strip_think_chunk('</think>正文', False)
    check("think中遇</think>→恢复", v == '正文' and a is True, f"got {v!r} a={a}")
    v, a = strip_think_chunk('普通正文无标签', True)
    check("无标签直通", v == '普通正文无标签' and a is True)
    v, a = strip_think_chunk('随便', False)
    check("think中无标签→丢弃", v == '' and a is False)

    print("== 跨 chunk 场景 ==")
    check("跨chunk think", stream(['<think>想想', '</think>{"a":1}']) == '{"a":1}')
    check("多轮think切换", stream(['A<think>x</think>B<think>y</think>C']) == 'ABC')
    check("空串不影响状态", stream(['<think>x', '', '</think>Y']) == 'Y')
    check("同chunk多think交替", stream(['<think>a</think>甲<think>b</think>乙']) == '甲乙')

    print("== 旧bug精确复现（本bug修复前输出''）==")
    check("旧bug场景现在输出正文", stream(['<think>让我先想想这是记忆JSON</think>{"a":1}']) == '{"a":1}')

    print("ALL THINK STRIP TESTS PASSED")


if __name__ == "__main__":
    main()
