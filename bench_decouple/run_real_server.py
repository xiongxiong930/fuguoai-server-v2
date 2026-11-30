"""阶段0本地真服务启动器：注入离线桩 + 临时配置（lazy_init 开 + 隔离端口），
起真实 app.py 的 WebSocketServer/HTTPServer，退出时恢复 data/.config.yaml。

只本地，不碰 canary/159，不改生产代码。压测期间热加载 watchdog 轮询同一份
稳定配置，压完 kill → finally 恢复原文件。

用法：python3 run_real_server.py [ws_port] [http_port]
默认 18000 / 18002。
"""
import atexit
import os
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

WS_PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 18000
HTTP_PORT = int(sys.argv[2]) if len(sys.argv) > 2 else 18002
# STAGE0_BACKLOG：压测不同 backlog 拐点用；不设则走代码默认 2048
_BACKLOG_OVERRIDE = os.environ.get("STAGE0_BACKLOG", "")

CFG = os.path.join(ROOT, "data", ".config.yaml")
BAK = CFG + ".stage0-bak"

# 1) 注入离线依赖桩（mcp/markitdown/cnlunar），使 app 可 import
import local_stub  # noqa: F401,E402

# 2) 自愈：若上次进程被 SIGKILL（atexit/finally 不执行）留下 BAK，先用它还原
# CFG，避免污染累积。BAK 永远是"进入本启动器之前的原始配置"快照。
if os.path.exists(BAK):
    try:
        shutil.copy2(BAK, CFG)
        os.remove(BAK)
        print("stage0: self-healed leftover config from previous killed run", flush=True)
    except Exception as e:
        print(f"stage0: self-heal FAILED: {e}", flush=True)

# 备份真值源并写临时配置（纯文本覆盖，退出恢复）
_orig = None
if os.path.exists(CFG):
    shutil.copy2(CFG, BAK)
    with open(CFG, "r", encoding="utf-8") as fh:
        _orig = fh.read()

_tmp_cfg = (
    "lazy_init:\n"
    "  enabled: true\n"
    "server:\n"
    f"  port: {WS_PORT}\n"
    f"  http_port: {HTTP_PORT}\n"
    f"  websocket: ws://127.0.0.1:{WS_PORT}/fuguoai/v1/\n"
    + (f"  backlog: {_BACKLOG_OVERRIDE}\n" if _BACKLOG_OVERRIDE else "")
    + "enable_websocket_ping: true\n"
    # connection.py:435 硬编码读 config["fuguoai"] 作为 welcome_msg，本地需补最小段
    "fuguoai:\n"
    "  type: welcome\n"
    "  audio_params:\n"
    "    format: opus\n"
    "    sample_rate: 24000\n"
    "    channels: 1\n"
    "    frame_duration: 60\n"
)
with open(CFG, "w", encoding="utf-8") as fh:
    fh.write(_tmp_cfg)
print(f"stage0: temp config written (ws={WS_PORT} http={HTTP_PORT}, lazy_init=true)", flush=True)


def _restore():
    try:
        if _orig is not None:
            with open(CFG, "w", encoding="utf-8") as fh:
                fh.write(_orig)
        elif os.path.exists(CFG):
            os.remove(CFG)
        if os.path.exists(BAK):
            os.remove(BAK)
        print("stage0: config restored", flush=True)
    except Exception as e:
        print(f"stage0: restore FAILED: {e}", flush=True)


# atexit 恢复：app.main() 的 wait_for_exit 收到 SIGTERM/SIGINT 后走 finally
# 正常退出 → atexit 触发。双保险见下方 finally（atexit 只跑一次，幂等）。
# 不注册 signal.signal：app 的 loop.add_signal_handler 会接管，重复注册反而冲突。
atexit.register(_restore)

# 3) 阶段0极薄：monkeypatch 全局模块装配为空（只压连接层，跳过 VAD/ASR/LLM 等
# provider）。本地缺 onnxruntime/silero，且这些与连接层容量无关。lazy_init 开时
# 每连接组件也不建 → 纯连接层基线。STAGE0_FULL=1 可关闭 patch 用完整装配。
if os.environ.get("STAGE0_FULL", "0") != "1":
    import fuguoai_core.utils.modules_initialize as _mi  # noqa: E402

    def _thin_init(*_a, **_kw):
        print("stage0: modules_initialize patched -> EMPTY (thin gateway)", flush=True)
        return {}

    _mi.initialize_modules = _thin_init

# 4) 进程内自观测：把线程数/RSS/FD 写进 METRICS gauge，压测脚本从 /metrics 读。
# 沙箱禁 ps，外部采样拿不到，故在服务进程内采（resource.ru_maxrss 单位为字节 on macOS）。
def _install_observer():
    import asyncio as _a
    import resource as _res
    import threading as _th
    from fuguoai_core.utils.metrics import METRICS as _M

    async def _tick():
        while True:
            try:
                _M.set_gauge("fuguoai_stage0_threads", _th.active_count())
                _rss = _res.getrusage(_res.RUSAGE_SELF).ru_maxrss
                _M.set_gauge("fuguoai_stage0_rss_mb", round(_rss / 1024 / 1024, 1))
                try:
                    _M.set_gauge("fuguoai_stage0_fd", len(__import__("os").listdir("/dev/fd")))
                except Exception:
                    pass
            except Exception:
                pass
            await _a.sleep(1.0)

    _a.create_task(_tick())
    print("stage0: in-process observer installed", flush=True)


# 5) 起真实 app（finally 双保险恢复）
try:
    import app as _app  # noqa: E402
    import asyncio  # noqa: E402

    async def _main_with_obs():
        _install_observer()
        await _app.main()

    asyncio.run(_main_with_obs())
finally:
    _restore()
