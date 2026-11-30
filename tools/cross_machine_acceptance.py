"""阶段3 跨机分片验收脚本（真 Redis / 多机环境可直接跑）。

用法：
  # A) 本地自检（fakeredis，无需 Redis server）——验证脚本与后端逻辑本身
  python3 tools/cross_machine_acceptance.py --fakeredis

  # B) 真 Redis 单机自检（有一台机 + Redis 即可，模拟两个 wid）
  FUGUOAI_REDIS_URL=redis://host:6379/0 python3 tools/cross_machine_acceptance.py

  # C) 真两机：两机各自设不同 FUGUOAI_WORKER_ID，连同一 Redis，
  #    按 STAGE3_SHARDING.md §6 步骤跑（本脚本的 publish/owner/route 语义
  #    在两机进程间天然成立，因为归属与 inbox 都在共享 Redis）。

退出码 0=全过，非0=失败。只写 fuguoai: 前缀键，结束清理自己写的测试键。
"""
from __future__ import annotations

import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from fuguoai_core.utils import device_bus_redis as bus

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name}  {detail}")


def build_client(fake: bool):
    if fake:
        import fakeredis
        return fakeredis.FakeStrictRedis()
    url = os.environ.get("FUGUOAI_REDIS_URL")
    if not url:
        raise SystemExit("请设置 FUGUOAI_REDIS_URL 或加 --fakeredis")
    import redis
    c = redis.from_url(url, decode_responses=False)
    c.ping()
    return c


def main():
    fake = "--fakeredis" in sys.argv
    c = build_client(fake)
    print(f"模式: {'fakeredis(本地自检)' if fake else '真 Redis'}")

    # 用两个 wid 模拟跨机；真两机时各进程只配置自己的 wid
    wid_a = "acceptA"
    wid_b = "acceptB"
    dev = "accept_dev_001"

    # 清理上次残留
    for k in (f"fuguoai:dev:{dev}", f"fuguoai:inbox:{wid_a}", f"fuguoai:inbox:{wid_b}"):
        c.delete(k)

    print("\n== 1. publish / owner_of 归属 ==")
    bus.configure(client=c, wid=wid_a, ttl=30)
    check("publish_device 成功", bus.publish_device(dev))
    check("owner_of=A", bus.owner_of(dev) == wid_a, f"got={bus.owner_of(dev)}")

    print("\n== 2. touch_device 归属者续期 / 非归属者拒续 ==")
    ttl_before = c.ttl(f"fuguoai:dev:{dev}")
    # 节流可能导致 touch 不发命令，强制清节流表后测
    with bus._RENEW_LOCK:
        bus._LAST_RENEW.clear()
    check("归属者 touch 成功", bus.touch_device(dev))
    bus.configure(client=c, wid=wid_b, ttl=30)  # 切到 B（清节流）
    check("非归属者 touch 被拒", not bus.touch_device(dev))
    check("归属仍 A", bus.owner_of(dev) == wid_a)

    print("\n== 3. 原子 unpublish：B 不能删 A 的归属 ==")
    check("B unpublish 不误删", not bus.unpublish_device(dev))
    check("归属仍 A(未被 B 删)", bus.owner_of(dev) == wid_a)
    bus.configure(client=c, wid=wid_a, ttl=30)
    check("A unpublish 成功", bus.unpublish_device(dev))
    check("归属已清空", bus.owner_of(dev) is None)

    print("\n== 4. route_message 跨 worker 投递 ==")
    # 真跨机语义：设备归属 B（由 B 处理），A 进程发现归属非己 → route 投递到 B 的 inbox。
    # route_message 对 owner==当前 wid 返回 False（本地处理不投递），故必须以 A 身份调用。
    bus.configure(client=c, wid=wid_b, ttl=30)
    bus.publish_device(dev)  # 归属 B
    bus.configure(client=c, wid=wid_a, ttl=30)  # 切到 A 身份发起跨机路由
    check("route 到 B 的 inbox", bus.route_message(dev, {"type": "ping", "n": 1}))
    items = c.xrange(f"fuguoai:inbox:{wid_b}")
    check("inbox 收到 1 条", len(items) == 1, f"got={len(items)}")
    if items:
        fields = items[0][1]
        check("device_id 字段正确", fields.get(b"device_id") == dev.encode())

    print("\n== 5. 消费组投递 + ACK ==")
    # 建组（SKIPMKSTREAM 兼容已有 stream）
    try:
        c.xgroup_create(f"fuguoai:inbox:{wid_b}", "fuguoai", id="0", mkstream=True)
    except Exception:
        pass  # BUSYGROUP 已存在
    resp = c.xreadgroup("fuguoai", "consumer1", {f"fuguoai:inbox:{wid_b}": ">"}, count=1, block=100)
    check("XREADGROUP 读到消息", bool(resp), f"resp={resp}")
    if resp:
        msg_id = resp[0][1][0][0]
        check("XACK 成功", c.xack(f"fuguoai:inbox:{wid_b}", "fuguoai", msg_id) == 1)

    print("\n== 6. snapshot 可观测 ==")
    snap = bus.snapshot()
    check("snapshot 是 dict", isinstance(snap, dict))

    # 清理
    for k in (f"fuguoai:dev:{dev}", f"fuguoai:inbox:{wid_a}", f"fuguoai:inbox:{wid_b}"):
        c.delete(k)

    print(f"\n结果: PASS={PASS} FAIL={FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
