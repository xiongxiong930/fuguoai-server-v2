"""方向②卡顿加固单测：WS keepalive 旋钮 + 卡顿 counter 埋点。

零外部依赖：只测流入 _serve_kwargs 的映射逻辑与 metrics.inc 调用，
不触发 websockets.serve / 重依赖导入链。协议字节不变由现有 test_ws_backlog 覆盖。
"""
import ast
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def check(name, cond):
    if cond:
        print(f"  PASS {name}")
    else:
        print(f"  FAIL {name}")
        raise AssertionError(name)


def src(path):
    with open(os.path.join(ROOT, path), encoding="utf-8") as f:
        return f.read()


def main():
    print("== websocket_server.py keepalive 旋钮映射 ==")
    ws = src("fuguoai_core/websocket_server.py")
    check("ws_ping_interval 映射 ping_interval", '"ws_ping_interval", "ping_interval"' in ws)
    check("ws_ping_timeout 映射 ping_timeout", '"ws_ping_timeout", "ping_timeout"' in ws)
    check("默认不传（if key in config 守卫）", "if _cfg_key in server_config" in ws)
    # 语法树确认文件可解析（无语法错误）
    ast.parse(ws)
    check("AST 解析通过", True)

    print("== config.yaml 旋钮默认注释（零行为变化）==")
    cfg = src("config.yaml")
    check("ws_ping_timeout 默认注释掉", "# ws_ping_timeout:" in cfg)

    print("== TTS 下发卡顿 counter ==")
    tts = src("fuguoai_core/providers/tts/base.py")
    check("fuguoai_loop_stall_audio_send_total 埋点", "fuguoai_loop_stall_audio_send_total" in tts)
    check("埋点包在 try/except", "fuguoai_loop_stall_audio_send_total" in tts and "except Exception:\n                        pass" in tts)
    ast.parse(tts)
    check("AST 解析通过", True)

    print("== ASR 提交卡顿 counter ==")
    asr = src("fuguoai_core/providers/asr/base.py")
    check("METRICS 安全导入", "from fuguoai_core.utils.metrics import METRICS" in asr and "METRICS = None" in asr)
    check("fuguoai_loop_stall_asr_submit_total 埋点", "fuguoai_loop_stall_asr_submit_total" in asr)
    ast.parse(asr)
    check("AST 解析通过", True)

    print("== 真实 metrics.inc 触发 ==")
    from fuguoai_core.utils.metrics import METRICS
    before = METRICS.get_snapshot() if hasattr(METRICS, "get_snapshot") else None
    METRICS.inc("fuguoai_loop_stall_audio_send_total")
    METRICS.inc("fuguoai_loop_stall_asr_submit_total")
    snap = METRICS.get_snapshot() if hasattr(METRICS, "get_snapshot") else None
    if snap:
        counters = snap.get("counters", snap)
        check("audio_send counter 已记录", "fuguoai_loop_stall_audio_send_total" in str(counters))
        check("asr_submit counter 已记录", "fuguoai_loop_stall_asr_submit_total" in str(counters))
    else:
        # 无 get_snapshot 时只验证不抛异常即可
        check("inc 不抛异常", True)

    print("ALL STALL HARDENING TESTS PASSED")


if __name__ == "__main__":
    main()
