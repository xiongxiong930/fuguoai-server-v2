"""跨进程/跨机设备路由总线抽象（阶段3）。

把 connection_registry 依赖的 5 个原语从具体实现抽象为可插拔后端，
使 registry 切换后端时零改动。另有 touch_device 心跳续期原语（跨机必需）。

五个原语（与 proc_ipc 逐一对齐）：
  publish_device / unpublish_device / owner_of / route_message / start_poller
  touch_device —— 跨机 Redis 归属 TTL 续期；file/noop 后端零行为。

后端（DEVICE_BUS_BACKEND 环境变量，默认 auto）：
  auto   — FUGUOAI_WORKER_ID 存在则用 file，否则 noop（单进程零行为变化）
  file   — 同机多进程，复用 proc_ipc（data/.ipc 共享目录，已验证）
  noop   — 单进程，全部 no-op
  redis  — 跨机，device_bus_redis（需 redis-py + FUGUOAI_REDIS_URL；
           未配置/未安装依赖时保持 no-op，绝不崩溃）

redis 后端也可由测试直接 device_bus_redis.configure(fakeredis_client) 注入。
生产跨机部署见 bench_decouple/STAGE3_SHARDING.md §6。
"""
from __future__ import annotations

import os
from typing import Any, Callable, Optional

_BACKEND = os.environ.get("DEVICE_BUS_BACKEND", "auto").strip().lower()
_WID = os.environ.get("FUGUOAI_WORKER_ID", "")


def _pick() -> str:
    if _BACKEND == "auto":
        return "file" if _WID else "noop"
    return _BACKEND if _BACKEND in ("file", "noop", "redis") else "noop"


_backend = _pick()
_impl = None

if _backend == "file":
    from fuguoai_core.utils import proc_ipc as _impl  # noqa: F401
elif _backend == "redis":
    try:
        from fuguoai_core.utils import device_bus_redis as _redis  # noqa: F401
        _url = os.environ.get("FUGUOAI_REDIS_URL", "").strip()
        _wid = os.environ.get("FUGUOAI_WORKER_ID", "")
        if _url:
            import redis as _redis_py
            _redis.configure(_redis_py.Redis.from_url(_url), wid=_wid)
        # 无论是否配了 URL，都把 _impl 指向 redis 模块：
        # 未配置 client 时其 enabled()=False，所有操作 no-op（可后续 configure 注入）
        _impl = _redis
    except Exception:
        _impl = None  # redis-py 未装 / 配置错误 → no-op，不崩


def backend() -> str:
    return _backend


def enabled() -> bool:
    return bool(_impl and _impl.enabled())


def publish_device(device_id: str) -> bool:
    return bool(_impl.publish_device(device_id)) if _impl else False


def unpublish_device(device_id: str) -> bool:
    return bool(_impl.unpublish_device(device_id)) if _impl else False


def touch_device(device_id: str) -> bool:
    """归属 TTL 续期；旧后端没有该原语时安全 no-op。"""
    fn = getattr(_impl, "touch_device", None) if _impl else None
    return bool(fn(device_id)) if fn else False


def owner_of(device_id: str) -> Optional[str]:
    return _impl.owner_of(device_id) if _impl else None


def route_message(device_id: str, message: Any) -> bool:
    return bool(_impl.route_message(device_id, message)) if _impl else False


def start_poller(on_message: Callable[[str, str], None]) -> bool:
    return bool(_impl.start_poller(on_message)) if _impl else False


def stop_poller() -> None:
    if _impl:
        _impl.stop_poller()


def snapshot() -> dict:
    base = {"backend": _backend, "wid": _WID, "enabled": enabled()}
    if _impl:
        try:
            base.update(_impl.snapshot())
        except Exception:
            pass
    return base
