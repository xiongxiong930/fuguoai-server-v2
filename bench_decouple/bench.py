"""压测客户端：起 N 个 WS 连接，测握手成功率、心跳延迟、服务端资源。

用法：python3 bench.py <连接数> <持续秒数> [speak比例]
输出一行 JSON 结果，便于分档对比。
"""
import asyncio
import json
import statistics
import sys
import time

import websockets

N = int(sys.argv[1]) if len(sys.argv) > 1 else 100
DURATION = float(sys.argv[2]) if len(sys.argv) > 2 else 3.0
SPEAK_RATIO = float(sys.argv[3]) if len(sys.argv) > 3 else 0.3
import os
URI = f"ws://127.0.0.1:{os.environ.get('PORT', '18700')}"


async def one_conn(idx, latencies, errors):
    try:
        async with websockets.connect(URI, open_timeout=20) as ws:
            t0 = time.perf_counter()
            await ws.send(json.dumps({"type": "hello"}))
            welcome = json.loads(await asyncio.wait_for(ws.recv(), timeout=20))
            if welcome.get("type") != "welcome":
                errors.append(f"c{idx}:no-welcome")
                return
            latencies.append((time.perf_counter() - t0) * 1000)

            # 心跳：每秒一次
            deadline = time.monotonic() + DURATION
            while time.monotonic() < deadline:
                ts = time.perf_counter()
                await ws.send(json.dumps({"type": "ping", "ts": ts}))
                pong = json.loads(await asyncio.wait_for(ws.recv(), timeout=20))
                if pong.get("type") == "pong":
                    latencies.append((time.perf_counter() - ts) * 1000)
                # 按比例发 speak（模拟真实说话，走 worker 池）
                if (idx % 100) / 100.0 < SPEAK_RATIO:
                    await ws.send(json.dumps({"type": "speak", "text": "你好"}))
                await asyncio.sleep(1.0)
    except Exception as e:
        errors.append(f"c{idx}:{type(e).__name__}:{str(e)[:60]}")


async def fetch_stats():
    try:
        async with websockets.connect(URI, open_timeout=20) as ws:
            await ws.send(json.dumps({"type": "__stats__"}))
            return json.loads(await asyncio.wait_for(ws.recv(), timeout=20))
    except Exception as e:
        return {"error": str(e)}


def pct(data, p):
    if not data:
        return None
    s = sorted(data)
    return round(s[min(len(s) - 1, int(len(s) * p))], 2)


async def main():
    latencies, errors = [], []
    t0 = time.perf_counter()
    await asyncio.gather(*[one_conn(i, latencies, errors) for i in range(N)])
    wall = time.perf_counter() - t0
    stats = await fetch_stats()

    ok = N - len({e.split(":")[0] for e in errors})
    result = {
        "requested": N,
        "connected_ok": ok,
        "connect_fail": len({e.split(":")[0] for e in errors}),
        "wall_s": round(wall, 2),
        "handshake_p50_ms": pct(latencies[:N], 0.5),
        "heartbeat_p50_ms": pct(latencies[N:], 0.5),
        "heartbeat_p95_ms": pct(latencies[N:], 0.95),
        "heartbeat_p99_ms": pct(latencies[N:], 0.99),
        "errors_sample": errors[:5],
        "server": stats,
    }
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
