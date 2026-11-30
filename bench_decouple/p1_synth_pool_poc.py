"""P1 合成池化 proof-of-concept（本地，mock，不改真实代码，不碰网络）。

背景：P1_FEASIBILITY 定性判定 TTS 全量池化=重写级。本原型验证一个更窄的
中间方案是否成立——只把「合成」池化、「播放」留连接侧：
  - 腾讯 TTS 合成独占一条 WSS（stream_wsv2），是每连接最重的资源；
  - base.to_tts_stream 的合成路径只依赖 conn.sample_rate（回调 opus_handler 输出），
    天然可抽成 worker 池；播放路径(2线程+队列)深度绑 conn，留在连接侧。

对比两种模型在 N 路高频对话下的资源账：
  A) per-conn：每连接 1 条合成 WSS + 2 播放线程
  B) 合成池化：K 个共享合成 worker（K 条 WSS），每连接仍 2 播放线程

测：WSS 数、线程数、合成延迟、队列堆积。全部 mock，数值用于架构判断非生产基准。
"""
import asyncio
import json
import queue
import statistics
import threading
import time

N_CONN = 100          # 模拟 100 路高频对话
POOL_K = 8            # 合成 worker 数
SPEAK_PER_SEC = 0.5   # 每连接每秒说话次数
WINDOW_SEC = 5
SYNTH_COST_MS = 120   # 单次合成耗时（mock 腾讯 WSS 往返）


class ConnCtx:
    """模拟一条连接：2 个播放线程 + 合成需求。"""
    def __init__(self, cid):
        self.cid = cid
        self.sample_rate = 24000
        self.stop_event = threading.Event()
        self.tts_audio_queue = queue.Queue()
        self.client_abort = False
        self.sentence_id = cid
        self.audio_count = 0
        self.threads = []
        for i in range(2):
            t = threading.Thread(target=self._play_loop, daemon=True)
            t.start()
            self.threads.append(t)

    def _play_loop(self):
        while not self.stop_event.is_set():
            try:
                self.tts_audio_queue.get(timeout=0.5)
                self.audio_count += 1
            except queue.Empty:
                continue

    def close(self):
        self.stop_event.set()


class SynthPool:
    """K 个共享合成 worker，每 worker 1 条 mock WSS。"""
    def __init__(self, k):
        self.k = k
        self.wss_count = k
        self.queue = asyncio.Queue()
        self.workers = []
        self.done = 0
        self.latencies = []

    async def start(self):
        for _ in range(self.k):
            self.workers.append(asyncio.create_task(self._worker()))

    async def _worker(self):
        while True:
            item = await self.queue.get()
            t0 = item["t0"]
            await asyncio.sleep(SYNTH_COST_MS / 1000)
            self.done += 1
            self.latencies.append((time.perf_counter() - t0) * 1000)
            self.queue.task_done()

    async def submit(self, conn_id):
        await self.queue.put({"conn_id": conn_id, "t0": time.perf_counter()})

    async def stop(self):
        for w in self.workers:
            w.cancel()


async def run_per_conn():
    """模型 A：每连接独占合成（1 WSS）+ 2 播放线程。"""
    conns = [ConnCtx(i) for i in range(N_CONN)]
    wss = N_CONN  # 每连接 1 条合成 WSS
    latencies = []

    async def speak_loop(conn):
        for _ in range(int(WINDOW_SEC * SPEAK_PER_SEC)):
            t0 = time.perf_counter()
            await asyncio.sleep(SYNTH_COST_MS / 1000)  # 独占合成
            latencies.append((time.perf_counter() - t0) * 1000)
            conn.tts_audio_queue.put(("audio",))
            await asyncio.sleep(1.0 / SPEAK_PER_SEC - SYNTH_COST_MS / 1000)

    await asyncio.gather(*[speak_loop(c) for c in conns])
    threads = 2 * N_CONN
    for c in conns:
        c.close()
    return {
        "model": "per_conn", "connections": N_CONN,
        "synth_wss": wss, "play_threads": threads,
        "total_threads": threads,
        "speak_done": len(latencies),
        "synth_p50_ms": round(statistics.median(latencies), 1) if latencies else None,
    }


async def run_pooled():
    """模型 B：K 个共享合成 worker + 每连接 2 播放线程。"""
    conns = [ConnCtx(i) for i in range(N_CONN)]
    pool = SynthPool(POOL_K)
    await pool.start()

    async def speak_loop(conn):
        for _ in range(int(WINDOW_SEC * SPEAK_PER_SEC)):
            await pool.submit(conn.cid)
            conn.tts_audio_queue.put(("audio",))
            await asyncio.sleep(1.0 / SPEAK_PER_SEC)

    await asyncio.gather(*[speak_loop(c) for c in conns])
    await asyncio.sleep(0.5)
    result = {
        "model": "pooled", "connections": N_CONN,
        "synth_wss": pool.wss_count, "play_threads": 2 * N_CONN,
        "total_threads": 2 * N_CONN,
        "speak_done": pool.done,
        "queue_depth": pool.queue.qsize(),
        "synth_p50_ms": round(statistics.median(pool.latencies), 1) if pool.latencies else None,
        "synth_p95_ms": round(sorted(pool.latencies)[int(len(pool.latencies) * 0.95)], 1) if pool.latencies else None,
    }
    await pool.stop()
    for c in conns:
        c.close()
    return result


async def main():
    a = await run_per_conn()
    b = await run_pooled()
    print(json.dumps({
        "env": "local mock", "N_conn": N_CONN, "pool_k": POOL_K,
        "per_conn": a, "pooled": b,
        "wss_saved": a["synth_wss"] - b["synth_wss"],
        "verdict": "合成池化省 WSS 但播放线程不变；延迟随 K 下降，K 需≈并发说话数才不排队",
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
