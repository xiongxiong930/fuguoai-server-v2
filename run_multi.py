"""fuguoai 多进程分片启动器（MVP，默认未启用）。

用法（替代 python app.py）：
    FUGUOAI_WORKERS=4 python run_multi.py

原理：
  - os.fork() 起 N 个 worker，每个 worker 独立跑 app.main()（独立 asyncio loop）。
  - WS(8000) / HTTP(8002) 通过 SO_REUSEPORT 让内核把新连接分散到各 worker。
  - 父进程只做子进程监管：任一 worker 退出立即拉起，SIGTERM 优雅关闭全部。

限制（MVP 阶段，需知悉）：
  - connection_registry 仍是进程内内存字典：同进程内消息正常；
    跨进程 send_to_device / 对讲 relay 尚未转发（待 IPC 层补齐）。
  - 指标 /metrics 每进程独立，聚合需外层做。

设计上默认关闭：不设 FUGUOAI_WORKERS 时本启动器直接 exec app.py，零行为变化。
"""
import os
import sys
import signal
import time
import subprocess


def main():
    n = int(os.environ.get("FUGUOAI_WORKERS", "0") or "0")
    if n <= 1:
        # 未启用分片：直接把本进程替换成原入口，零行为变化
        os.execv(sys.executable, [sys.executable, "app.py"])

    children = {}
    stopping = {"v": False}

    def spawn(i):
        env = dict(os.environ)
        env["FUGUOAI_WORKER_ID"] = str(i)
        env["FUGUOAI_WORKER_TOTAL"] = str(n)
        p = subprocess.Popen([sys.executable, "app.py"], env=env)
        children[p.pid] = i
        print("[multi] worker %d started pid=%d" % (i, p.pid), flush=True)

    def on_signal(signum, frame):
        stopping["v"] = True
        print("[multi] signal %d, terminating workers" % signum, flush=True)
        for pid in list(children):
            try:
                os.kill(pid, signal.SIGTERM)
            except Exception:
                pass

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    for i in range(n):
        spawn(i)

    while not stopping["v"]:
        time.sleep(1.0)
        for pid, i in list(children.items()):
            rc = p = None
            try:
                p = subprocess.Popen  # noqa
                r = os.waitpid(pid, os.WNOHANG)
                if r[0] == 0:
                    continue
                rc = os.waitstatus_to_exitcode(r[1])
            except ChildProcessError:
                rc = -1
            if rc is not None:
                print("[multi] worker %d pid=%d exited rc=%s, respawning" % (i, pid, rc), flush=True)
                children.pop(pid, None)
                if not stopping["v"]:
                    spawn(i)

    for pid in list(children):
        try:
            os.waitpid(pid, 0)
        except Exception:
            pass
    print("[multi] all workers stopped", flush=True)


if __name__ == "__main__":
    main()
