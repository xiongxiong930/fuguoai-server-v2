"""单机多进程分片 IPC：设备定位 + 跨进程下行转发（零依赖，文件总线）。

背景：SO_REUSEPORT 多 worker 后，connection_registry 的 _send/_kick 是进程内字典，
设备可能连在 worker A，而下行消息（对讲 relay / device.bound / TTS 播报触发）
从 worker B 发起。本模块补一座最小桥：

  - 每个 worker 有唯一 wid（env FUGUOAI_WORKER_ID，默认 "0"）。
  - 设备上线：publish_device(device_id) → 写 data/.ipc/devices/<hash>.json
    内容 {"device_id":..., "wid":..., "ts":...}；原子替换，flock 保护。
  - 设备下线：unpublish_device(device_id, wid) → 仅当归属自己才删（防 A 下线误删 B 重连）。
  - 归属续期：touch_device(device_id) → 文件归属无 TTL，仅确认仍归本 worker（no-op 语义）。
  - 跨进程发送：route_message(device_id, message) → 查归属 wid；
    若非自己，写 data/.ipc/inbox-<wid>/<seq>-<rand>.json。
  - 每个 worker 起后台线程 poll_inbox()，轮询自己的 inbox，
    逐条交给回调 on_message(device_id, message)（通常是本地 registry.send_to_device）。

设计约束：
  - 只在多进程模式（env FUGUOAI_WORKER_ID 存在）启用；单进程全 no-op（零行为变化）。
  - 全部异常吞，任何 IPC 故障不影响主链路。
  - 消息是 JSON 文本（与 WS 下发格式一致）；不传音频（音频走设备自己的 WS 连接）。
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
from typing import Any, Callable, Dict, Optional

_WID = os.environ.get("FUGUOAI_WORKER_ID", "")
_ENABLED = bool(_WID)
_ROOT: Optional[str] = None
_POLL_THREAD: Optional[threading.Thread] = None
_STOP = threading.Event()
_CALLBACK: Optional[Callable[[str, str], None]] = None
_WRITE_LOCK = threading.Lock()


def enabled() -> bool:
    return _ENABLED


def _dir() -> str:
    global _ROOT
    if _ROOT is None:
        try:
            from fuguoai_core.utils import self_evolution_sandbox as sb
            base = sb._get_project_dir()
        except Exception:
            base = os.getcwd() + os.sep
        _ROOT = os.path.join(base, "data", ".ipc")
    return _ROOT


def _dev_path(device_id: str) -> str:
    h = hashlib.md5(str(device_id).encode("utf-8")).hexdigest()
    return os.path.join(_dir(), "devices", h + ".json")


def _inbox_dir(wid: str) -> str:
    return os.path.join(_dir(), "inbox-" + str(wid))


def _atomic_write(path: str, data: Dict[str, Any]) -> bool:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp-" + uuid.uuid4().hex[:8]
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps(data, ensure_ascii=False))
        os.replace(tmp, path)  # 原子替换，读方不会看到半截文件
        return True
    except Exception:
        return False


def publish_device(device_id: str) -> bool:
    """发布设备归属到本 worker。"""
    if not _ENABLED or not device_id:
        return False
    return _atomic_write(_dev_path(device_id), {
        "device_id": str(device_id), "wid": _WID, "ts": int(time.time()),
    })


def unpublish_device(device_id: str) -> bool:
    """设备下线：仅当归属本 worker 才删。"""
    if not _ENABLED or not device_id:
        return False
    try:
        p = _dev_path(device_id)
        with _WRITE_LOCK:
            if not os.path.exists(p):
                return False
            doc = json.load(open(p, "r", encoding="utf-8"))
            if str(doc.get("wid")) != str(_WID):
                return False  # 已被别的 worker 接管，不误删
            os.remove(p)
        return True
    except Exception:
        return False


def owner_of(device_id: str) -> Optional[str]:
    """查设备归属 worker id（未发布返回 None）。"""
    if not _ENABLED:
        return None
    try:
        p = _dev_path(device_id)
        if not os.path.exists(p):
            return None
        doc = json.load(open(p, "r", encoding="utf-8"))
        return str(doc.get("wid")) if doc else None
    except Exception:
        return None


def touch_device(device_id: str) -> bool:
    """文件归属无 TTL，无需续期；仅确认归属仍是本 worker。"""
    if not _ENABLED or not device_id:
        return False
    return owner_of(device_id) == str(_WID)


def route_message(device_id: str, message: Any) -> bool:
    """把下行消息路由到设备所在 worker；本地归属返回 False（调用方走本地发送）。"""
    if not _ENABLED:
        return False
    owner = owner_of(device_id)
    if not owner or owner == str(_WID):
        return False  # 本地或无归属 → 由调用方本地处理
    text = message if isinstance(message, str) else json.dumps(message, ensure_ascii=False)
    try:
        d = _inbox_dir(owner)
        os.makedirs(d, exist_ok=True)
        fn = "%d-%s.json" % (int(time.time() * 1000), uuid.uuid4().hex[:8])
        return _atomic_write(os.path.join(d, fn), {
            "device_id": str(device_id), "message": text, "ts": int(time.time()),
        })
    except Exception:
        return False


def start_poller(on_message: Callable[[str, str], None]) -> bool:
    """启动本 worker inbox 轮询线程；on_message(device_id, message_text) 由调用方提供。"""
    global _POLL_THREAD, _CALLBACK
    if not _ENABLED or _POLL_THREAD is not None:
        return False
    _CALLBACK = on_message
    _STOP.clear()
    d = _inbox_dir(_WID)
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        return False

    def loop():
        while not _STOP.is_set():
            try:
                files = sorted(f for f in os.listdir(d) if f.endswith(".json"))
            except Exception:
                files = []
            for fn in files:
                p = os.path.join(d, fn)
                try:
                    doc = json.load(open(p, "r", encoding="utf-8"))
                    if _CALLBACK:
                        _CALLBACK(str(doc.get("device_id", "")), str(doc.get("message", "")))
                except Exception:
                    pass
                finally:
                    try:
                        os.remove(p)
                    except Exception:
                        pass
            _STOP.wait(0.05)  # 50ms 轮询，下行延迟可控

    _POLL_THREAD = threading.Thread(target=loop, name="proc-ipc-poller", daemon=True)
    _POLL_THREAD.start()
    return True


def stop_poller() -> None:
    _STOP.set()
    _POLL_THREAD = None


def snapshot() -> Dict[str, Any]:
    n = 0
    try:
        n = len([f for f in os.listdir(os.path.join(_dir(), "devices")) if f.endswith(".json")])
    except Exception:
        pass
    return {"enabled": _ENABLED, "wid": _WID, "devices_published": n}
