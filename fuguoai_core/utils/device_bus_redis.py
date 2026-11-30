"""device_bus 的 Redis 跨机后端（阶段3跨机落地，可选依赖 redis-py）。

设计（与 STAGE3_SHARDING.md 对齐，键名/消费组语义一致）：
  - 设备归属：SET fuguoai:dev:<device_id> <wid> EX <ttl>；心跳续期由 touch_device 调，
    Lua 仅归属者能 EXPIRE，内部按 TTL/3 节流。用逐设备键而非 Hash 字段，
    因为 Redis Hash field 无独立 TTL，逐键 EX 支持掉线自动过期。
  - 原子下线：Lua 仅当 GET==wid 才 DEL，防 A 误删 B 重连后的归属。
  - 下行路由：XADD fuguoai:inbox:<wid> * device_id <id> message <json> ts <ts>
  - 收消息：XREADGROUP GROUP fuguoai <consumer> COUNT n BLOCK 100 STREAMS inbox >，
    处理成功 XACK；启动/定时 XAUTOCLAIM 兜底已消费未 ACK 的悬挂消息（消费者崩溃）。

依赖：redis-py（pip install redis）。未安装时 device_bus 的 redis 后端保持 no-op，
不影响单进程/文件总线。测试可注入 fakeredis client（见 tests/test_device_bus_redis.py）。

只本地实现与验证；生产跨机部署需真 Redis + 多机环境（见 STAGE3_SHARDING.md §6）。
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from typing import Any, Callable, Optional

_TTL = int(os.environ.get("FUGUOAI_DEVICE_TTL", "300"))  # 设备归属过期秒数
_PREFIX = "fuguoai:dev:"
_INBOX = "fuguoai:inbox:"
_GROUP = "fuguoai"
_CLAIM_MIN_IDLE = int(os.environ.get("FUGUOAI_CLAIM_IDLE_MS", "60000"))

_client = None          # 全局 Redis client（可注入）
_WID = os.environ.get("FUGUOAI_WORKER_ID", "")
_CONSUMER = f"{_WID}-{uuid.uuid4().hex[:6]}"
_STOP = threading.Event()
_POLL_THREAD: Optional[threading.Thread] = None
_CALLBACK: Optional[Callable[[str, str], None]] = None

# Lua：仅当归属等于期望 wid 才删除（原子，跨进程/跨机防误删）
_LUA_UNPUBLISH = """
local cur = redis.call('GET', KEYS[1])
if cur == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""

# Lua：仅当归属仍是本 wid 才续期，防 A 过期后 B 接管、A 的迟到心跳把 B 的归属续上。
_LUA_TOUCH = """
local cur = redis.call('GET', KEYS[1])
if cur == ARGV[1] then
    return redis.call('EXPIRE', KEYS[1], ARGV[2])
end
return 0
"""

# 续期节流：1 个设备每 TTL/3 秒最多一次 SET/EXPIRE，避免高频连接把 Redis 打满。
_RENEW_LOCK = threading.Lock()
_LAST_RENEW: dict = {}


def configure(client=None, wid: str = None, ttl: int = None) -> None:
    """注入 Redis client / wid / TTL。生产由部署层调；测试注入 fakeredis。"""
    global _client, _WID, _CONSUMER, _TTL
    if client is not None:
        _client = client
    if wid is not None:
        _WID = str(wid)
        _CONSUMER = f"{_WID}-{uuid.uuid4().hex[:6]}"
    if ttl is not None:
        _TTL = int(ttl)
    with _RENEW_LOCK:
        _LAST_RENEW.clear()  # TTL/wid 变了，旧节流时间戳作废


def enabled() -> bool:
    return _client is not None and bool(_WID)


def publish_device(device_id: str) -> bool:
    if not enabled() or not device_id:
        return False
    try:
        _client.set(_PREFIX + str(device_id), str(_WID), ex=_TTL)
        return True
    except Exception:
        return False


def unpublish_device(device_id: str) -> bool:
    if not enabled() or not device_id:
        return False
    try:
        rc = _client.eval(_LUA_UNPUBLISH, 1, _PREFIX + str(device_id), str(_WID))
        return int(rc) == 1
    except Exception:
        return False


def touch_device(device_id: str) -> bool:
    """心跳续期设备归属：仅当归属仍是本 wid 才刷新 TTL；内部按 TTL/3 节流。"""
    if not enabled() or not device_id:
        return False
    now = time.monotonic()
    min_interval = max(1.0, _TTL / 3.0)
    with _RENEW_LOCK:
        last = _LAST_RENEW.get(device_id, 0.0)
        if now - last < min_interval:
            return True  # 节流窗口内视为已续期，避免高频连接刷 Redis
        if len(_LAST_RENEW) > 10000:
            _LAST_RENEW.clear()  # 防止历史设备 id 无限累积；清空只会导致多一次续期

    try:
        rc = _client.eval(
            _LUA_TOUCH, 1, _PREFIX + str(device_id), str(_WID), int(_TTL)
        )
        ok = int(rc) == 1
    except Exception:
        return False
    if ok:
        with _RENEW_LOCK:
            _LAST_RENEW[device_id] = now
    return ok


def owner_of(device_id: str) -> Optional[str]:
    if not enabled() or not device_id:
        return None
    try:
        v = _client.get(_PREFIX + str(device_id))
        return v.decode() if isinstance(v, bytes) else (str(v) if v else None)
    except Exception:
        return None


def route_message(device_id: str, message: Any) -> bool:
    if not enabled() or not device_id:
        return False
    owner = owner_of(device_id)
    if not owner or owner == str(_WID):
        return False  # 本地或无归属 → 调用方本地处理
    text = message if isinstance(message, str) else json.dumps(message, ensure_ascii=False)
    try:
        _client.xadd(
            _INBOX + owner,
            {"device_id": str(device_id), "message": text, "ts": str(int(time.time()))},
        )
        return True
    except Exception:
        return False


def _ensure_group(stream: str):
    try:
        _client.xgroup_create(stream, _GROUP, id="0", mkstream=True)
    except Exception:
        pass  # NOGROUP 之外的异常（如已存在）忽略；生产可校验 BUSYGROUP


def _decode(v):
    return v.decode() if isinstance(v, bytes) else v


def start_poller(on_message: Callable[[str, str], None]) -> bool:
    """启动消费组 poller：XREADGROUP + XACK + XAUTOCLAIM 兜底。"""
    global _POLL_THREAD, _CALLBACK
    if not enabled() or _POLL_THREAD is not None:
        return False
    _CALLBACK = on_message
    _STOP.clear()
    stream = _INBOX + str(_WID)
    _ensure_group(stream)

    def loop():
        last_claim = 0.0
        while not _STOP.is_set():
            try:
                # 1) 兜底：定期认领本 consumer 悬挂（上次崩前读未 ACK）的消息
                now = time.monotonic()
                if now - last_claim > 30:
                    try:
                        claimed = _client.xautoclaim(
                            stream, _GROUP, _CONSUMER,
                            min_idle_time=_CLAIM_MIN_IDLE, start_id="0-0", count=10,
                        )
                        # redis-py 返回 (next_id, [(id, fields), ...])；fakeredis 同
                        for _mid, fields in (claimed[1] if isinstance(claimed, tuple) else []):
                            _deliver(fields)
                    except Exception:
                        pass
                    last_claim = now

                # 2) 正常消费新消息
                resp = _client.xreadgroup(
                    _GROUP, _CONSUMER, {stream: ">"}, count=10, block=200
                )
                for _stream, items in (resp or []):
                    for mid, fields in items:
                        _deliver(fields)
                        try:
                            _client.xack(stream, _GROUP, mid)
                        except Exception:
                            pass
            except Exception:
                time.sleep(0.1)

    def _deliver(fields):
        if not _CALLBACK:
            return
        try:
            did = _decode(fields.get("device_id") or fields.get(b"device_id") or "")
            msg = _decode(fields.get("message") or fields.get(b"message") or "")
            if did:
                _CALLBACK(str(did), str(msg))
        except Exception:
            pass

    _POLL_THREAD = threading.Thread(target=loop, name="device-bus-redis-poller", daemon=True)
    _POLL_THREAD.start()
    return True


def stop_poller() -> None:
    _STOP.set()
    global _POLL_THREAD
    _POLL_THREAD = None


def snapshot() -> dict:
    return {"backend": "redis", "wid": _WID, "consumer": _CONSUMER,
            "enabled": enabled(), "ttl": _TTL,
            "renew_min_interval": max(1.0, _TTL / 3.0)}
