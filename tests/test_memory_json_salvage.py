"""记忆 JSON 修复单测：截断补全 + 字符串感知行注释（不误伤 URL）。

只 import 纯函数模块 json_salvage，不触碰 mem_local_short 的重依赖导入链。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fuguoai_core.providers.memory.mem_local_short.json_salvage import (
    salvage_truncated, strip_line_comments, repair_json_string,
)


def check(name, cond):
    if cond:
        print(f"  PASS {name}")
    else:
        print(f"  FAIL {name}")
        raise AssertionError(name)


def main():
    print("== strip_line_comments：只删引号外注释，不误伤 URL ==")
    s = '{"url": "http://example.com/a//b", "k": 1} // 尾注释\n'
    out = strip_line_comments(s)
    check("URL保留", "http://example.com/a//b" in out)
    check("引号外注释删除", "尾注释" not in out)
    check("结构不变", '"k": 1' in out)

    print("== repair_json_string：单引号/尾随逗号/BOM/注释 ==")
    r = repair_json_string('\ufeff{\'a\':1,} // c')
    check("BOM+单引号+尾逗号修复", r == '{"a":1}')

    print("== salvage_truncated：截断缺尾部闭合 ==")
    full = '{"时空档案":{"记忆立方":[{"内容":"A"},{"内容":"B"}]},"身份图谱":{}}'
    for cut in (len(full) - 1, len(full) - 2, len(full) - 5, len(full) - 12):
        frag = full[:cut]
        got = salvage_truncated(frag)
        ok = False
        if got:
            import json
            try:
                obj = json.loads(got)
                ok = isinstance(obj, dict) and "时空档案" in obj
            except Exception:
                ok = False
        check(f"截断@{cut}/{len(full)} 补全", ok)

    print("== salvage_truncated：最后一项不完整 ==")
    frag = '{"记忆立方":[{"内容":"A"},{"内容":"用户喜欢苹'
    got = salvage_truncated(frag)
    import json
    obj = json.loads(got) if got else None
    check("不完整项回退后仍合法dict", isinstance(obj, dict))
    check("完整项A保留", "A" in got)

    print("== salvage_truncated：数组顶层截断 ==")
    got = salvage_truncated('[{"a":1},{"b":2')
    obj = json.loads(got) if got else None
    check("顶层数组补全", isinstance(obj, list) and len(obj) == 2)

    print("== salvage_truncated：完全无法修复返回空 ==")
    check("纯噪声返回空", salvage_truncated("这不是JSON") == "")
    check("空串返回空", salvage_truncated("") == "")

    print("== 不误伤合法完整JSON ==")
    good = '{"a":1,"b":[1,2,3]}'
    check("完整JSON原样通过", salvage_truncated(good) == good)

    print("ALL MEMORY JSON SALVAGE TESTS PASSED")


if __name__ == "__main__":
    main()
