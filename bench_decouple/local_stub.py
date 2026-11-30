"""本地真链路压测的离线依赖桩（仅测试脚手架，不进生产代码路径）。

背景：本机 Python 3.13 缺 mcp / cnlunar / markitdown / uvloop 四个可选依赖，
但阶段 0 只压「连接层容量」——hello/ping/lazy_init metrics，不触发任何插件
函数体（cnlunar/markitdown 只在函数体内调用）也不调用 LLM/TTS/ASR。
仓库自带 mcp_stub.py 已注入 mcp；这里补 cnlunar / markitdown 两个纯 import
期占位，使 app.py 的插件 auto_import 链能走到 WebSocketServer 启动。

uvloop 缺失时 app.py 自带 try/except 降级 asyncio，无需桩。

用法：在启动真实服务前 `import local_stub`（见 run_real_server.py）。
"""
import sys
import types


def _stub_module(name, **attrs):
    m = types.ModuleType(name)
    m.__path__ = []
    for k, v in attrs.items():
        setattr(m, k, v)
    sys.modules[name] = m
    return m


# 仓库自带 mcp 桩（覆盖 import 期所有名字）
try:
    import mcp_stub  # noqa: F401  模块体即注入 sys.modules
except Exception:
    pass


class _MarkItDown:
    """插件函数体内才会实例化；压测不触发，占位即可。"""

    def __init__(self, *a, **kw):
        pass

    def convert(self, *a, **kw):
        raise RuntimeError("markitdown stub: 压测环境不支持文档转换")


_stub_module("markitdown", MarkItDown=_MarkItDown)


class _Lunar:
    """cnlunar.Lunar 只在 get_time 函数体内实例化；占位即可。"""

    def __init__(self, *a, **kw):
        self._data = {}

    def getLunarYear(self, *a, **kw):
        return ""

    def __getattr__(self, item):
        return lambda *a, **kw: ""


_stub_module("cnlunar", Lunar=_Lunar)

print("local_stub: injected mcp/markitdown/cnlunar", flush=True)
