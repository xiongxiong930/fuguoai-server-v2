"""阶段0服务端资源采样（macOS + Linux 双兼容）：按 PID 定时取线程数/FD/RSS。

从 run_real_server 启动后打印的 PID 采样，或传 --pgrep 关键字自动找。
输出 JSON 数组（每个采样点一行最终汇总），压测脚本再合并。

用法：python3 stage0_sample.py <pid> <持续秒数> [间隔=1.0]
"""
import json
import os
import sys
import time

PID = int(sys.argv[1]) if len(sys.argv) > 1 else os.getpid()
DURATION = float(sys.argv[2]) if len(sys.argv) > 2 else 10.0
INTERVAL = float(sys.argv[3]) if len(sys.argv) > 3 else 1.0

IS_MAC = sys.platform == "darwin"


def sample(pid):
    out = {"pid": pid}
    # 线程数
    try:
        if IS_MAC:
            import subprocess
            r = subprocess.run(["ps", "-M", "-p", str(pid)], capture_output=True, text=True, timeout=3)
            # 最后一行是总线程数
            lines = [l for l in r.stdout.splitlines() if l.strip()]
            out["threads"] = int(lines[-1].split()[-1]) if lines else None
        else:
            with open(f"/proc/{pid}/status") as fh:
                for line in fh:
                    if line.startswith("Threads:"):
                        out["threads"] = int(line.split()[1])
                        break
    except Exception:
        out["threads"] = None
    # FD
    try:
        out["fd"] = len(os.listdir(f"/dev/fd")) if IS_MAC else len(os.listdir(f"/proc/{pid}/fd"))
    except Exception:
        out["fd"] = None
    # RSS MB
    try:
        if IS_MAC:
            import subprocess
            r = subprocess.run(["ps", "-o", "rss=", "-p", str(pid)], capture_output=True, text=True, timeout=3)
            out["rss_mb"] = round(int(r.stdout.strip()) / 1024, 1)
        else:
            with open(f"/proc/{pid}/status") as fh:
                for line in fh:
                    if line.startswith("VmRSS:"):
                        out["rss_mb"] = round(int(line.split()[1]) / 1024, 1)
                        break
    except Exception:
        out["rss_mb"] = None
    return out


def main():
    samples = []
    deadline = time.monotonic() + DURATION
    while time.monotonic() < deadline:
        samples.append(sample(PID))
        time.sleep(INTERVAL)
    threads = [s["threads"] for s in samples if s.get("threads") is not None]
    rss = [s["rss_mb"] for s in samples if s.get("rss_mb") is not None]
    fds = [s["fd"] for s in samples if s.get("fd") is not None]
    summary = {
        "pid": PID,
        "n_samples": len(samples),
        "threads_min": min(threads) if threads else None,
        "threads_max": max(threads) if threads else None,
        "rss_mb_min": min(rss) if rss else None,
        "rss_mb_max": max(rss) if rss else None,
        "fd_max": max(fds) if fds else None,
    }
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    main()
