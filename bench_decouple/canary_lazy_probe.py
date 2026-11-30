"""canary 容器内跑：验证 lazy_init 端到端 —— hello 不建组件，listen 才建。"""
import asyncio
import json
import time
import urllib.request

import websockets

URI = "ws://127.0.0.1:8000/fuguoai/v1/"
DID = "lazy-probe-" + str(int(time.time()))


def metrics_lazy():
    try:
        raw = urllib.request.urlopen("http://127.0.0.1:8002/metrics", timeout=3).read().decode()
        out = {}
        for line in raw.splitlines():
            if "lazy_init" in line and not line.startswith("#"):
                parts = line.split()
                if len(parts) >= 2:
                    out[parts[0].split("{")[0]] = float(parts[-1])
        return out
    except Exception as e:
        return {"error": str(e)}


async def main():
    print("BEFORE:", metrics_lazy())
    async with websockets.connect(URI, additional_headers={"device-id": DID}, open_timeout=15) as ws:
        await ws.send(json.dumps({"type": "hello", "audio_params": {"sample_rate": 24000, "channels": 1, "format": "opus"}}))
        welcome = await asyncio.wait_for(ws.recv(), timeout=15)
        print("WELCOME:", welcome[:200])
        await asyncio.sleep(1.5)
        print("AFTER_HELLO:", metrics_lazy())
        # 发 listen start（真实活动）→ 应触发组件构建
        await ws.send(json.dumps({"type": "listen", "state": "start", "mode": "auto"}))
        await asyncio.sleep(3.0)
        print("AFTER_LISTEN:", metrics_lazy())
    print("DONE")


if __name__ == "__main__":
    asyncio.run(main())
