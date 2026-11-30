"""阶段0真链路压测客户端：对真实 app.py 的 WS 协议压「在线连接」容量。

与 bench.py（假网关 hello/ping/speak）不同，本脚本走真实协议：
  - ws://127.0.0.1:<port>/fuguoai/v1/
  - device-id header（真实握手要求）
  - hello: {type, audio_params}（真实字段）
  - ping: {type, ts}（心跳，真实字段）
  - 可选 listen: {type, state:start, mode:auto}（触发 lazy_init 构建）

服务端资源从 http://127.0.0.1:<http_port>/metrics 读（不依赖 shell）：
  - fuguoai_ws_connections_active（活跃连接 gauge）
  - fuguoai_lazy_init_*（懒初始化 4 个 counter）
  - 线程数/FD/内存由 run_real_server 同机的 proc 采样脚本给出（见 stage0_sample.py）

用法：python3 real_link_bench.py <连接数> <持续秒数> [说话比例=0.0]
输出一行 JSON，便于分档对比。只本地，不碰 canary/159。

注意：真服务 hello 会做私有配置拉取（get_private_config_from_api）。本地
data/.config.yaml 无 manager-api.url → 走 merge_configs 本地分支，不发外网请求。
"""
import asyncio
import json
import os
import statistics
import sys
import time
import urllib.request

import websockets

N = int(sys.argv[1]) if len(sys.argv) > 1 else 100
DURATION = float(sys.argv[2]) if len(sys.argv) > 2 else 5.0
SPEAK_RATIO = float(sys.argv[3]) if len(sys.argv) > 3 else 0.0
# 并发建连闸门：默认 0=不限（暴露 backlog 瓶颈）；设 >0 分批建连绕开瞬时 SYN 洪泛，
# 用于验证服务端本身容量（与 backlog 限制解耦）。
CONNECT_GATE = int(sys.argv[4]) if len(sys.argv) > 4 else 0
PORT = int(os.environ.get("WS_PORT", "18000"))
HPORT = int(os.environ.get("HTTP_PORT", "18002"))
URI = f"ws://127.0.0.1:{PORT}/fuguoai/v1/"


def fetch_metrics():
    try:
        raw = urllib.request.urlopen(
            f"http://127.0.0.1:{HPORT}/metrics", timeout=5
        ).read().decode()
        out = {}
        for line in raw.splitlines():
            if line.startswith("#") or not line.strip():
                continue
            parts = line.split()
            if len(parts) >= 2:
                name = parts[0].split("{")[0]
                try:
                    out[name] = out.get(name, 0.0) + float(parts[-1])
                except ValueError:
                    pass
        return out
    except Exception as e:
        return {"error": str(e)}


async def one_conn(idx, hello_lat, ping_lat, errors, ready_evt, sem=None):
    did = f"stage0-{idx:05d}-{int(time.time())}"
    acquired = False
    try:
        if sem is not None:
            await sem.acquire()  # 只闸门建连+握手，握手完立即释放
            acquired = True
        async with websockets.connect(
            URI, additional_headers={"device-id": did}, open_timeout=40
        ) as ws:
            t0 = time.perf_counter()
            await ws.send(json.dumps({
                "type": "hello",
                "audio_params": {"sample_rate": 24000, "channels": 1, "format": "opus"},
            }))
            welcome = await asyncio.wait_for(ws.recv(), timeout=40)
            hello_lat.append((time.perf_counter() - t0) * 1000)
            if acquired:
                sem.release()
                acquired = False

            # welcome 内容因协议版本而异（legacy 回显 config["fuguoai"]，可能无
            # type 字段；v3.0 有 type:"welcome"）。收到即视为握手成功，不苛求字段。
            try:
                wmsg = json.loads(welcome)
                if isinstance(wmsg, dict) and wmsg.get("type") not in (None, "welcome", "hello"):
                    errors.append(f"c{idx}:unexpected-welcome:{wmsg.get('type')}")
            except Exception:
                pass
            ready_evt.set()

            deadline = time.monotonic() + DURATION
            speaks = 0
            while time.monotonic() < deadline:
                ts = time.perf_counter()
                await ws.send(json.dumps({"type": "ping", "ts": ts}))
                try:
                    await asyncio.wait_for(ws.recv(), timeout=40)
                    ping_lat.append((time.perf_counter() - ts) * 1000)
                except asyncio.TimeoutError:
                    errors.append(f"c{idx}:ping-timeout")
                    break
                if SPEAK_RATIO > 0 and (idx % 100) / 100.0 < SPEAK_RATIO and speaks < 2:
                    await ws.send(json.dumps({"type": "listen", "state": "start", "mode": "auto"}))
                    speaks += 1
                await asyncio.sleep(1.0)
    except Exception as e:
        errors.append(f"c{idx}:{type(e).__name__}:{str(e)[:80]}")
    finally:
        if acquired:
            sem.release()


def pct(data, p):
    if not data:
        return None
    s = sorted(data)
    return round(s[min(len(s) - 1, int(len(s) * p))], 2)


async def main():
    before = fetch_metrics()
    hello_lat, ping_lat, errors = [], [], []
    ready_evt = asyncio.Event()
    sem = asyncio.Semaphore(CONNECT_GATE) if CONNECT_GATE > 0 else None

    t0 = time.perf_counter()
    await asyncio.gather(*[
        one_conn(i, hello_lat, ping_lat, errors, ready_evt, sem) for i in range(N)
    ])
    wall = time.perf_counter() - t0
    after = fetch_metrics()

    failed_ids = {e.split(":")[0] for e in errors if ":" in e}
    result = {
        "requested": N,
        "connected_ok": N - len(failed_ids),
        "connect_fail": len(failed_ids),
        "wall_s": round(wall, 2),
        "speak_ratio": SPEAK_RATIO,
        "hello_p50_ms": pct(hello_lat, 0.5),
        "hello_p95_ms": pct(hello_lat, 0.95),
        "ping_p50_ms": pct(ping_lat, 0.5),
        "ping_p99_ms": pct(ping_lat, 0.99),
        "errors_sample": errors[:6],
        "metrics_before": {k: v for k, v in before.items() if "lazy_init" in k or "connections" in k or "stage0" in k},
        "metrics_after": {k: v for k, v in after.items() if "lazy_init" in k or "connections" in k or "stage0" in k},
    }
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
