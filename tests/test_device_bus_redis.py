# -*- coding: utf-8 -*-
"""device_bus Redis 后端集成测试（fakeredis 内存实现，Redis 命令语义真实）。

验证 STAGE3_SHARDING.md 的 Redis Streams 落地清单 5 原语：
  1. publish/owner_of：跨 wid 归属可见 + TTL 设置
  2. unpublish Lua 原子：仅归属自己才删（防 A 误删 B）
  3. route_message：XADD 到归属 wid 的 inbox；本地归属不路由
  4. start_poller：消费组读 + XACK，回调收到字节一致
  5. XAUTOCLAIM 兜底：悬挂消息被重新认领

fakeredis[lua] 支持 Lua + Streams 消费组，已实测。不碰真 Redis/canary/159。
"""
import json
import os
import sys
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

fakeredis = pytest.importorskip("fakeredis")


@pytest.fixture
def redis_impl():
    import fuguoai_core.utils.device_bus_redis as impl
    r = fakeredis.FakeRedis()
    # worker 1 视角
    impl.configure(client=r, wid="1", ttl=60)
    yield impl, r
    impl.stop_poller()
    # 复位，避免污染其他测试
    impl.configure(client=None, wid="")


def test_publish_owner_ttl(redis_impl):
    impl, r = redis_impl
    assert impl.publish_device("devB") is True
    assert impl.owner_of("devB") == "1"
    assert r.ttl("fuguoai:dev:devB") > 0  # TTL 生效（掉线自动过期）


def test_atomic_unpublish_no_wrong_delete(redis_impl):
    impl, r = redis_impl
    impl.publish_device("devB")           # wid=1 发布
    impl.configure(wid="2")               # 切到 worker 2 视角
    assert impl.unpublish_device("devB") is False  # 非归属者删不掉
    assert impl.owner_of("devB") == "1"            # 归属仍在
    impl.configure(wid="1")
    assert impl.unpublish_device("devB") is True   # 归属者可删
    assert impl.owner_of("devB") is None


def test_touch_renews_ttl_only_for_owner(redis_impl):
    """跨机心跳续期：归属者才 EXPIRE；非归属者不能把别人的归属续上。"""
    impl, r = redis_impl
    impl.configure(ttl=10)
    impl.publish_device("devB")
    key = "fuguoai:dev:devB"
    r.expire(key, 3)
    assert r.ttl(key) <= 3
    assert impl.touch_device("devB") is True
    assert r.ttl(key) > 3

    # 节流窗口内立即再 touch：返回 True 但不重复打 Redis（TTL 不应被拉满）
    ttl_after_first = r.ttl(key)
    assert impl.touch_device("devB") is True
    assert r.ttl(key) <= ttl_after_first

    # 换成 worker 2：非归属者不能续期，也不能改归属
    impl.configure(wid="2", ttl=10)
    assert impl.touch_device("devB") is False
    assert impl.owner_of("devB") == "1"


def test_route_message_cross_worker(redis_impl):
    impl, r = redis_impl
    impl.publish_device("devB")           # 归属 1
    # 本地归属 → 不路由
    assert impl.route_message("devB", {"x": 1}) is False

    # 切到 worker 2 视角，发布 devC 归属 2；devB 归属仍是 1
    impl.configure(wid="2")
    impl.publish_device("devC")
    # worker 2 给 devB 发 → 路由到 inbox-1（归属是 1）
    msg = {"type": "downlink", "text": "hello"}
    assert impl.route_message("devB", msg) is True
    items = r.xrange("fuguoai:inbox:1")
    assert len(items) == 1
    fields = items[0][1]
    assert fields[b"device_id"] == b"devB"
    assert json.loads(fields[b"message"]) == msg


def test_poller_consumergroup_deliver_and_ack(redis_impl):
    impl, r = redis_impl
    impl.configure(wid="2")
    impl.publish_device("devB")  # 归属 2
    impl.configure(wid="1")
    msg = {"type": "downlink", "text": "via stream"}
    assert impl.route_message("devB", msg) is True  # 写入 inbox-2

    # worker 2 起 poller 收
    impl.configure(wid="2")
    got = []
    assert impl.start_poller(lambda did, m: got.append((did, m))) is True
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not got:
        time.sleep(0.05)
    assert len(got) == 1
    assert got[0][0] == "devB"
    assert json.loads(got[0][1]) == msg
    # XACK 后 pending 清零
    impl.stop_poller()
    pending = r.xpending("fuguoai:inbox:2", "fuguoai")
    assert pending["pending"] == 0


def test_xautoclaim_reclaims_suspended_message(redis_impl):
    """消费者崩溃前读走未 ACK 的悬挂消息，应被 XAUTOCLAIM 重新认领投递。"""
    impl, r = redis_impl
    impl.configure(wid="2")
    stream = "fuguoai:inbox:2"
    r.xadd(stream, {"device_id": "devB", "message": '{"type":"suspended"}'})
    impl._ensure_group(stream)
    # consumer c_dead 读走但不 ACK → 悬挂
    r.xreadgroup("fuguoai", "c_dead", {stream: ">"}, count=1)
    assert r.xpending(stream, "fuguoai")["pending"] == 1

    # XAUTOCLAIM 以新 consumer 认领（min_idle=0 立即认领）
    claimed = r.xautoclaim(stream, "fuguoai", impl._CONSUMER,
                           min_idle_time=0, start_id="0-0", count=10)
    items = claimed[1] if isinstance(claimed, (tuple, list)) else []
    assert len(items) == 1
    fields = items[0][1]
    assert fields[b"device_id"] == b"devB"
    assert json.loads(fields[b"message"]) == {"type": "suspended"}
    # 认领后 ACK，pending 清零
    r.xack(stream, "fuguoai", items[0][0])
    assert r.xpending(stream, "fuguoai")["pending"] == 0


def test_snapshot(redis_impl):
    impl, _ = redis_impl
    s = impl.snapshot()
    assert s["backend"] == "redis"
    assert s["wid"] == "1"
    assert s["enabled"] is True
