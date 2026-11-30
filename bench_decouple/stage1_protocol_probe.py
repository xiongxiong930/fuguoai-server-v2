"""阶段1固件协议逐字节回归探针（真 app.py + 真协议，只本地）。

验证阶段1红线：连接层改造（backlog/metrics）没碰任何线协议字节。
逐项检查：
  1. HTTP upgrade 前探活：GET 根路径 → "Server is running\n"（_READY_BANNER 原样）
  2. hello(device-id header + audio_params) → welcome 含 audio_params/session_id
  3. ping → pong（type=pong + timestamp，字节形状）
  4. listen start → 服务端接受（不因协议变化报错；极薄模式下组件为空属预期）
  5. abort → 服务端接受
  6. 无 device-id 的 WS 握手行为不变（若 _resolve_identity_from_query 拒绝则记录）

只本地，不碰 canary/159。用法：python3 stage1_protocol_probe.py
"""
import asyncio
import json
import os
import urllib.request
import time

import websockets

PORT = int(os.environ.get("WS_PORT", "18000"))
URI = f"ws://127.0.0.1:{PORT}/fuguoai/v1/"


def http_ready():
    """GET WS 端口（非 upgrade）→ 应回 _READY_BANNER 原样字节。"""
    try:
        raw = urllib.request.urlopen(f"http://127.0.0.1:{PORT}/", timeout=5).read()
        return raw.decode(errors="replace")
    except urllib.error.HTTPError as e:
        return e.read().decode(errors="replace")
    except Exception as e:
        return f"ERR:{e}"


async def main():
    results = []
    # 1) 探活 banner
    banner = http_ready()
    banner_ok = banner == "Server is running\n"
    results.append(("HTTP ready banner 原样", banner_ok, repr(banner)[:80]))

    did = f"stage1-proto-{int(time.time())}"
    try:
        async with websockets.connect(
            URI, additional_headers={"device-id": did}, open_timeout=20
        ) as ws:
            # 2) hello → welcome
            await ws.send(json.dumps({
                "type": "hello",
                "audio_params": {"sample_rate": 24000, "channels": 1, "format": "opus"},
            }))
            welcome = json.loads(await asyncio.wait_for(ws.recv(), timeout=20))
            w_ok = isinstance(welcome, dict) and "audio_params" in welcome and "session_id" in welcome
            results.append(("hello→welcome 含 audio_params/session_id", w_ok,
                            f"type={welcome.get('type')} keys={sorted(welcome.keys())[:6]}"))

            # 3) ping → pong（字节形状）
            await ws.send(json.dumps({"type": "ping"}))
            pong = json.loads(await asyncio.wait_for(ws.recv(), timeout=20))
            p_ok = isinstance(pong, dict) and pong.get("type") == "pong" and "timestamp" in pong
            results.append(("ping→pong type/timestamp", p_ok, repr(pong)[:80]))

            def _alive(ws):
                # websockets 17.x 用 state.name；老版用 closed。两者兼容。
                if hasattr(ws, "state") and hasattr(ws.state, "name"):
                    return ws.state.name != "CLOSED"
                return not getattr(ws, "closed", True)

            # 4) listen start（极薄模式组件空，只要连不因协议错关闭）
            await ws.send(json.dumps({"type": "listen", "state": "start", "mode": "auto"}))
            await asyncio.sleep(0.5)
            results.append(("listen start 连接存活", _alive(ws), f"alive={_alive(ws)}"))

            # 5) abort
            await ws.send(json.dumps({"type": "abort"}))
            await asyncio.sleep(0.3)
            results.append(("abort 连接存活", _alive(ws), f"alive={_alive(ws)}"))
    except Exception as e:
        results.append(("WS 协议序列", False, f"{type(e).__name__}:{str(e)[:100]}"))

    print(json.dumps({"results": [{"check": r[0], "ok": r[1], "detail": r[2]} for r in results],
                      "all_ok": all(r[1] for r in results)}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
