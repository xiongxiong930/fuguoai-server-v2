#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""容量健康端点 /capacity 回归测试。

契约：
  - 活跃会话 < 阈值且无熔断开路 -> 200 accepting=True
  - 活跃会话 >= 阈值            -> 503 overloaded
  - 存在 open 熔断               -> 503 circuit_open
  - 阈值取 config.capacity.max_active_sessions，缺省 80
用法：python3 tests/test_capacity_endpoint.py
"""
import os
import sys
import json
import asyncio

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fuguoai_core.http_server import SimpleHttpServer
import fuguoai_core.http_server as hmod

_results = []


def check(name, cond, detail=""):
    _results.append((name, cond))
    mark = "PASS" if cond else "FAIL"
    print(f"[{mark}] {name}" + (f"  -- {detail}" if detail else ""))


class _Req:
    """aiohttp request 替身：handle_capacity 不读 request 内容。"""
    pass


class _CB:
    def __init__(self, state):
        self._state = state

    def snapshot(self):
        return {"name": "tts", "state": self._state}


def run_case(active, max_active, circuits, config):
    hmod.METRICS.snapshot_gauges = lambda: {
        "fuguoai_ws_connections_active": {"x": float(active)}
    }
    hmod.all_breakers = lambda: [_CB(s) for s in circuits]
    hmod.get_config = lambda: config
    srv = SimpleHttpServer({"server": {"auth_key": "test-key"}})
    resp = asyncio.get_event_loop().run_until_complete(srv.handle_capacity(_Req()))
    return resp.status, json.loads(resp.text)


def main():
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    st, body = run_case(10, 80, ["closed"], {})
    check("空闲接客 200", st == 200 and body["accepting"] is True, f"st={st} {body}")
    check("回显阈值", body["max_active_sessions"] == 80, str(body))

    st, body = run_case(80, 80, ["closed"], {})
    check("满载 503 overloaded", st == 503 and body["reason"] == "overloaded", f"st={st} {body}")

    st, body = run_case(79, 80, ["open"], {})
    check("熔断开路 503 circuit_open", st == 503 and body["reason"] == "circuit_open", f"st={st} {body}")

    st, body = run_case(10, 80, ["closed"], {"capacity": {"max_active_sessions": 3}})
    check("配置阈值覆盖默认", st == 503 and body["max_active_sessions"] == 3, f"st={st} {body}")

    loop.close()
    failed = [n for n, ok in _results if not ok]
    if failed:
        print(f"\n❌ {len(failed)} 个用例失败: {failed}")
        sys.exit(1)
    print(f"\n✅ 全部 {len(_results)} 个 /capacity 用例通过")


if __name__ == "__main__":
    main()
