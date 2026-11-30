"""极薄 WS 网关 MVP（连接层与计算层解耦验证）。

目的：用同一套压测脚本对比两种模式的容量差异——
  MODE=thin  每连接只有 O(1) 轻量状态，不建 TTS/ASR/LLM/Memory；
             业务请求扔进固定大小的 worker 池（WORKERS 个），与连接数解耦。
  MODE=heavy 保守模拟当前生产架构：每连接起 HEAVY_THREADS 个常驻线程 +
             HEAVY_MB MB "组件内存"（只模拟线程和内存，未模拟真实上游
             WSS 握手，因此比真实架构更乐观）。

自观测：客户端发 __stats__ 消息，网关回进程内实时状态（连接数、线程数、
内存、FD、worker 数、队列峰值、speak 计数）。

注意：这是本地架构可行性 MVP，不碰 canary/159，不入 git，不 commit。
"""
import asyncio
import os
import platform
import resource
import threading
import time

import websockets

MODE = os.environ.get("MODE", "thin").lower()
WORKERS = int(os.environ.get("WORKERS", "8"))
HEAVY_THREADS = int(os.environ.get("HEAVY_THREADS", "4"))
HEAVY_MB = int(os.environ.get("HEAVY_MB", "2"))
PORT = int(os.environ.get("PORT", "18700"))
BACKLOG = int(os.environ.get("BACKLOG", "2048"))

_conns = {}          # id -> conn dict
_seq = 0
_speak_queue = asyncio.Queue()
_heavy_threads = []  # (thread, stop_event)
_stats = {
    "connect_total": 0,
    "connect_closed": 0,
    "hello_total": 0,
    "ping_total": 0,
    "speak_total": 0,
    "speak_done": 0,
    "queue_peak": 0,
}


def rss_mb():
    r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return r / 1024 / 1024 if platform.system() == "Darwin" else r / 1024


def fd_count():
    try:
        return len(os.listdir("/dev/fd"))
    except Exception:
        return -1


async def worker_loop(idx):
    while True:
        await _speak_queue.get()
        try:
            q = _speak_queue.qsize()
            if q > _stats["queue_peak"]:
                _stats["queue_peak"] = q
            await asyncio.sleep(0.01)   # 模拟一次 ASR/LLM/TTS 处理耗时
            _stats["speak_done"] += 1
        finally:
            _speak_queue.task_done()


def heavy_attach():
    """模拟当前架构：每连接常驻若干线程 + 组件内存。"""
    stop = threading.Event()

    def spin():
        while not stop.is_set():
            time.sleep(0.5)

    for _ in range(HEAVY_THREADS):
        t = threading.Thread(target=spin, daemon=True)
        t.start()
        _heavy_threads.append((t, stop))
    buf = bytearray(HEAVY_MB * 1024 * 1024)   # 组件内存占位，防止被优化掉
    buf[0] = 1
    return stop, buf


def heavy_detach(stop, buf):
    if stop is not None:
        stop.set()
    del buf


def snapshot():
    return {
        "mode": MODE,
        "connections": len(_conns),
        "threads": threading.active_count(),
        "rss_mb": round(rss_mb(), 1),
        "fd": fd_count(),
        "workers": WORKERS,
        "queue_now": _speak_queue.qsize(),
        "stats": dict(_stats),
    }


async def handler(ws):
    global _seq
    _seq += 1
    cid = _seq
    heavy = None
    _stats["connect_total"] += 1
    _conns[cid] = {"t": time.time(), "heavy": MODE == "heavy"}
    if MODE == "heavy":
        heavy = heavy_attach()

    try:
        async for raw in ws:
            try:
                msg = __import__("json").loads(raw)
            except Exception:
                continue
            mtype = msg.get("type")
            if mtype == "__stats__":
                await ws.send(__import__("json").dumps(snapshot()))
            elif mtype == "hello":
                _stats["hello_total"] += 1
                await ws.send(__import__("json").dumps({
                    "type": "welcome", "session_id": f"s{cid}",
                }))
            elif mtype == "ping":
                _stats["ping_total"] += 1
                await ws.send(__import__("json").dumps({
                    "type": "pong", "ts": msg.get("ts"),
                }))
            elif mtype == "speak":
                _stats["speak_total"] += 1
                await _speak_queue.put({"cid": cid, "text": msg.get("text", "")})
    except Exception:
        pass
    finally:
        _conns.pop(cid, None)
        _stats["connect_closed"] += 1
        if heavy is not None:
            heavy_detach(*heavy)


async def main():
    for i in range(WORKERS):
        asyncio.create_task(worker_loop(i))
    async with websockets.serve(handler, "127.0.0.1", PORT, max_size=2**20, backlog=BACKLOG):
        print(f"gateway ready mode={MODE} workers={WORKERS} port={PORT} "
              f"backlog={BACKLOG} heavy_threads={HEAVY_THREADS} heavy_mb={HEAVY_MB}", flush=True)
        await asyncio.Future()


if __name__ == "__main__":
    asyncio.run(main())
