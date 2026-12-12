#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""OTA 按设备归属下发 WS 地址（入口分流）回归测试。

覆盖：
  - affinity 关闭：OTA 地址 = server.websocket（现网零行为变化）
  - affinity 开启且有归属：返回归属节点的 ws_url
  - affinity 开启但解析失败：回退 server.websocket
  - handle_get（无 device_id）不受影响
用法：python3 tests/test_ota_affinity.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fuguoai_core.api.ota_handler import OTAHandler

_results = []


def check(name, cond, detail=""):
    _results.append((name, bool(cond)))
    mark = "PASS" if cond else "FAIL"
    print(f"[{mark}] {name}" + (f"  -- {detail}" if detail else ""))


def main():
    cfg = {
        "server": {"websocket": "ws://gw.fuguoai.cn:8000/fuguoai/v1/", "auth_key": "k"},
    }
    h = OTAHandler(cfg)

    # 1) affinity 关闭：原样返回
    check("关闭时返回配置地址",
          h._websocket_address("127.0.0.1", 8000, "D1") == cfg["server"]["websocket"])

    # 2) 开启 + 归属 canary
    import fuguoai_core.api.ota_handler as omod
    # monkeypatch 导入的函数来源：device_affinity.ws_url_for
    import fuguoai_core.utils.device_affinity as aff
    orig_enabled, orig_ws = aff.enabled, aff.ws_url_for
    aff.enabled = lambda: True
    aff.ws_url_for = lambda did: "ws://gw-canary.fuguoai.cn:8000/fuguoai/v1/" if did == "D1" else None

    check("归属设备返回 canary 地址",
          h._websocket_address("127.0.0.1", 8000, "D1") == "ws://gw-canary.fuguoai.cn:8000/fuguoai/v1/")
    check("无归属回退配置地址",
          h._websocket_address("127.0.0.1", 8000, "D2") == cfg["server"]["websocket"])

    # 3) _build_websocket_section 带 device_id
    sec = h._build_websocket_section("C1", "D1", 8000)
    check("section 用归属地址", sec["url"] == "ws://gw-canary.fuguoai.cn:8000/fuguoai/v1/", str(sec))

    # 4) 解析异常回退
    def boom(did):
        raise RuntimeError("aff down")
    aff.ws_url_for = boom
    check("解析异常回退原地址",
          h._websocket_address("127.0.0.1", 8000, "D1") == cfg["server"]["websocket"])

    # 5) 无 device_id 不触发 affinity
    aff.ws_url_for = lambda did: "ws://SHOULD-NOT-USE/"
    check("无 device_id 不查归属",
          h._websocket_address("127.0.0.1", 8000) == cfg["server"]["websocket"])

    aff.enabled, aff.ws_url_for = orig_enabled, orig_ws

    failed = [n for n, ok in _results if not ok]
    if failed:
        print(f"\n❌ {len(failed)} 个用例失败: {failed}")
        sys.exit(1)
    print(f"\n✅ 全部 {len(_results)} 个 OTA 归属分流用例通过")


if __name__ == "__main__":
    main()
