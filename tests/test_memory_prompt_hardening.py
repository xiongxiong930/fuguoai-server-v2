"""记忆总结 prompt 加固 + 空返回处理单测。

不触发 mem_local_short 重依赖导入链：用 AST/源码断言结构，
并用纯函数 extract_json_data 验证散文/JSON 两种输出的处理边界。
"""
import ast
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def check(name, cond, detail=""):
    if cond:
        print(f"  PASS {name}")
    else:
        print(f"  FAIL {name} {detail}")
        raise AssertionError(name)


def src(path):
    with open(os.path.join(ROOT, path), encoding="utf-8") as f:
        return f.read()


def main():
    print("== mem_local_short.py AST/结构 ==")
    mls = src("fuguoai_core/providers/memory/mem_local_short/mem_local_short.py")
    ast.parse(mls)
    check("AST 解析通过", True)
    check("对话历史框标记", "待总结的对话历史（仅作提取素材" in mls)
    check("历史结束标记", "===== 历史结束 =====" in mls)
    check("唯一任务指令", "你的唯一任务" in mls and "禁止续写故事" in mls)
    check("不改 system prompt 核心", "输出格式必须为可解析的json字符串" in mls)
    check("空返回单独打点", "记忆总结LLM返回空内容" in mls)
    check("空返回 continue 不写记忆", "LLM返回空内容" in mls and "continue" in mls)

    print("== 输出边界：散文 vs JSON ==")
    from fuguoai_core.providers.memory.mem_local_short.json_salvage import salvage_truncated
    story = '好，短故事，武汉味，一口气讲完——\n\n黄陂有个卖藕的爹爹，姓张...'
    check("散文不被当成JSON救回", salvage_truncated(story) == "")
    good = '{"时空档案":{"记忆立方":[]},"关系网络":{},"待响应":{},"高光语录":[]}'
    check("合法记忆JSON通过", salvage_truncated(good) == good)
    truncated = '{"时空档案":{"记忆立方":[{"事件":"测试'
    rescued = salvage_truncated(truncated)
    check("截断JSON被救回", bool(rescued) and '"时空档案"' in rescued)

    print("ALL MEMORY PROMPT HARDENING TESTS PASSED")


if __name__ == "__main__":
    main()
