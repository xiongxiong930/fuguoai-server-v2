# -*- coding: utf-8 -*-
"""device_bus 抽象层单测：后端选择 + file/noop 透传，registry 零改动切换的基础。"""
import importlib
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def _load(backend=None, wid=None):
    if backend is None:
        os.environ.pop("DEVICE_BUS_BACKEND", None)
    else:
        os.environ["DEVICE_BUS_BACKEND"] = backend
    if wid is None:
        os.environ.pop("FUGUOAI_WORKER_ID", None)
    else:
        os.environ["FUGUOAI_WORKER_ID"] = str(wid)
    import fuguoai_core.utils.device_bus as bus
    importlib.reload(bus)
    return bus


def test_auto_no_worker_id_is_noop():
    bus = _load(backend="auto", wid=None)
    assert bus.backend() == "noop"
    assert bus.enabled() is False
    assert bus.publish_device("d") is False
    assert bus.touch_device("d") is False
    assert bus.owner_of("d") is None
    assert bus.route_message("d", "x") is False
    assert bus.start_poller(lambda *_: None) is False


def test_auto_with_worker_id_is_file():
    bus = _load(backend="auto", wid=3)
    assert bus.backend() == "file"
    assert bus.enabled() is True
    assert bus.snapshot()["wid"] == "3"
    os.environ.pop("FUGUOAI_WORKER_ID", None)


def test_explicit_noop():
    bus = _load(backend="noop", wid=5)
    assert bus.backend() == "noop"
    assert bus.enabled() is False
    os.environ.pop("FUGUOAI_WORKER_ID", None)


def test_unknown_backend_falls_back_noop():
    bus = _load(backend="bogus", wid=5)
    assert bus.backend() == "noop"
    os.environ.pop("FUGUOAI_WORKER_ID", None)


def test_redis_backend_no_url_is_noop():
    """redis 后端：未配置 FUGUOAI_REDIS_URL 时保持 no-op（不崩溃、不误连）。
    真正注入 client 的行为见 test_device_bus_redis.py。"""
    os.environ.pop("FUGUOAI_REDIS_URL", None)
    bus = _load(backend="redis", wid=1)
    assert bus.backend() == "redis"
    assert bus.enabled() is False
    assert bus.publish_device("d") is False
    assert bus.touch_device("d") is False
    assert bus.route_message("d", "x") is False
    os.environ.pop("FUGUOAI_WORKER_ID", None)
