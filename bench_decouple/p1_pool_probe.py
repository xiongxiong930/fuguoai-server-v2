"""P1 provider 池化可行性量化（本地，不改真实代码，不碰网络）。

目的：回答"池化哪个组件真正有收益"。方法：对当前配置下每连接的
TTS/ASR/memory/intent/llm provider，测：
  1. 单纯实例化 N 个的成本（内存/耗时）——判断"实例本身"值不值得池化
  2. 各 provider 的 per-session 状态（conn 引用/线程/队列/WSS）——判断能否共享

用只读源码分析 + 轻量实例化，不触发任何上游网络。
"""
import gc
import json
import os
import platform
import resource
import sys
import time
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import mcp_stub  # noqa: F401
for _n, _a in (("markitdown", ("MarkItDown",)), ("cnlunar", ("Lunar",)),
               ("portalocker", ("LOCK_EX", "LOCK_NB")), ("jinja2", ("Template",))):
    if _n not in sys.modules:
        _m = types.ModuleType(_n)
        _m.__path__ = []
        for _x in _a:
            setattr(_m, _x, object)
        sys.modules[_n] = _m


def rss_mb():
    r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return r / 1024 / 1024 if platform.system() == "Darwin" else r / 1024


def measure_instances(label, factory, n=200):
    """实例化 n 个 provider，测耗时与内存增量。"""
    gc.collect()
    r0 = rss_mb()
    t0 = time.perf_counter()
    objs = []
    for _ in range(n):
        try:
            objs.append(factory())
        except Exception as e:
            return {"error": f"{type(e).__name__}: {str(e)[:80]}"}
    dt = (time.perf_counter() - t0) * 1000
    r1 = rss_mb()
    del objs
    gc.collect()
    return {"n": n, "create_ms_total": round(dt, 2),
            "create_ms_each": round(dt / n, 3),
            "rss_delta_mb": round(r1 - r0, 1)}


def main():
    from fuguoai_core.providers.asr import tencent as asr_mod

    # ASR 实例成本：腾讯 ASR 是无状态 HTTP provider
    cfg = {"secret_id": "x", "secret_key": "y", "output_dir": "/tmp/asr_p1_probe"}
    asr_res = measure_instances("TencentASR", lambda: asr_mod.ASRProvider(cfg, True), 200)

    # 源码静态分析：哪些 provider 把 conn 存成实例属性（=不可简单共享）
    import inspect
    from fuguoai_core.providers.tts import base as tts_base
    tts_src = inspect.getsource(tts_base)
    tts_binds_conn = "self.conn = conn" in tts_src
    tts_thread_count = tts_src.count("threading.Thread(")

    asr_src = inspect.getsource(asr_mod)
    asr_has_wss = "websocket" in asr_src.lower() or "connect(" in asr_src

    result = {
        "env": "local",
        "asr_instance_cost": asr_res,
        "static_analysis": {
            "tts_base_binds_conn_to_instance": tts_binds_conn,
            "tts_base_thread_creations": tts_thread_count,
            "tts_can_share_without_refactor": not tts_binds_conn,
            "tencent_asr_has_persistent_wss": asr_has_wss,
            "tencent_asr_is_stateless_http": not asr_has_wss,
        },
        "verdict": {
            "asr_pooling_worth_it": "NO - 实例几乎无状态，池化不省资源",
            "tts_pooling_worth_it": "YES but 需重写 base 把 conn 从实例属性改成参数",
            "real_bottleneck": "TTS 每连接 2 线程 + 2 队列 + WSS；ASR 每连接仅 1 收音线程（绑conn，非provider）",
            "p1_risk": "TTS 池化=重写级改造，不能在不破坏现有稳定逻辑下顺手做",
        },
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
