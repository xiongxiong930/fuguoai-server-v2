# -*- coding: utf-8 -*-
"""阶段3：proc_ipc 跨进程路由集成测试（两个独立进程，共享文件总线）。

验证立项阶段3的核心验收点：设备 A 归 worker 1、设备 B 归 worker 2 时，
从 worker 1 发起对 B 的下行消息能跨进程路由到 worker 2 并被其 poller 回调收到。

用 multiprocessing 起两个真进程（不是线程），各自 FUGUOAI_WORKER_ID 不同，
共享一个临时 IPC 根（monkeypatch proc_ipc._ROOT），避免污染真 data/.ipc。

进程 A（wid=1）：publish 设备 A 和设备 B（模拟"设备 B 也上线，但归属 A 之外的判断
由 owner_of 决定"）——实际测法见下：

场景：
  1. worker A(wid=1) publish_device("dev-B-owned-by-2")? 不行，归属由 publish 者 wid 决定。
  正确场景：worker B(wid=2) publish 设备 devB → 归属 2。
  2. worker A(wid=1) 查 owner_of("devB") == "2"（跨进程可见）。
  3. worker A(wid=1) send_to_device 本地未命中 → route_message("devB", msg) → 写 inbox-2。
  4. worker B(wid=2) 的 poller 收到 msg → 回调验证。
  5. worker A(wid=1) unpublish 不存在的 devB → 不误删 B 的归属。

只本地，不碰 canary/159，不依赖真服务。
"""
import json
import multiprocessing as mp
import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

IPC_ROOT = None  # 子进程继承（fork）后共享


def _setup(wid):
    os.environ["FUGUOAI_WORKER_ID"] = str(wid)
    # 强制重新加载 proc_ipc，使其读取新的 WID
    import importlib
    import fuguoai_core.utils.proc_ipc as ipc
    importlib.reload(ipc)
    ipc._ROOT = IPC_ROOT
    return ipc


def worker_b(ipc_root, ready_q, got_q):
    """worker 2：发布 devB，起 poller 收消息。"""
    global IPC_ROOT
    IPC_ROOT = ipc_root
    ipc = _setup(2)
    ipc.publish_device("devB")
    owned = ipc.touch_device("devB")  # 归属者续期：file 后端无 TTL，仅确认归属
    got = []

    def on_message(device_id, message):
        got.append((device_id, message))

    ipc.start_poller(on_message)
    ready_q.put(owned)
    # 等最多 5s 收消息
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not got:
        time.sleep(0.05)
    got_q.put(got)
    ipc.stop_poller()


def test_cross_process_route():
    global IPC_ROOT
    ctx = mp.get_context("fork")  # macOS 默认 spawn，这里显式 fork 以继承 IPC_ROOT
    tmp = tempfile.mkdtemp(prefix="stage3-ipc-")
    IPC_ROOT = tmp

    ready_q = ctx.Queue()
    got_q = ctx.Queue()
    p_b = ctx.Process(target=worker_b, args=(tmp, ready_q, got_q))
    p_b.start()
    try:
        assert ready_q.get(timeout=10) is True, "worker B 未就绪或归属确认失败"

        ipc_a = _setup(1)
        ipc_a._ROOT = tmp

        # 1) 跨进程可见：A 查 devB 归属 = 2；A 不是归属者，touch 应失败
        assert ipc_a.owner_of("devB") == "2", "跨进程归属不可见"
        assert ipc_a.touch_device("devB") is False, "非归属者不应确认续期成功"

        # 2) A 本地 route_message → 写 inbox-2
        msg = {"type": "test_downlink", "text": "hello from worker 1"}
        assert ipc_a.route_message("devB", msg) is True, "路由失败"

        # 3) B 的 poller 收到
        got = got_q.get(timeout=10)
        assert len(got) == 1, f"B 未收到消息: {got}"
        did, payload = got[0]
        assert did == "devB"
        assert json.loads(payload) == msg

        # 4) A 本地归属未命中（route_message 本地设备应返回 False）
        ipc_a.publish_device("devA")
        assert ipc_a.route_message("devA", {"x": 1}) is False, "本地设备不该路由"

        # 5) A unpublish devB 不误删 B 的归属
        assert ipc_a.unpublish_device("devB") is False
        assert ipc_a.owner_of("devB") == "2", "A 误删了 B 的归属"

        # 6) 清理 A 发布的 devA
        assert ipc_a.unpublish_device("devA") is True
    finally:
        p_b.join(timeout=10)
        if p_b.is_alive():
            p_b.terminate()
            p_b.join(timeout=5)
        # 恢复环境变量，避免污染同进程其他测试
        os.environ.pop("FUGUOAI_WORKER_ID", None)


def test_single_process_noop():
    """单进程（无 FUGUOAI_WORKER_ID）下所有 IPC 操作 no-op，零行为变化。"""
    os.environ.pop("FUGUOAI_WORKER_ID", None)
    import importlib
    import fuguoai_core.utils.proc_ipc as ipc
    importlib.reload(ipc)
    assert ipc.enabled() is False
    assert ipc.publish_device("x") is False
    assert ipc.touch_device("x") is False
    assert ipc.owner_of("x") is None
    assert ipc.route_message("x", "msg") is False
