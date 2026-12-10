"""WS 鉴权冒充漏洞回归测试（2026-12-10）。

漏洞：websocket_server._handle_auth 在 device_ws_auth 开启、缺 token 时
无条件放行；helloHandle 不校验 _v30_auth_ok → 任意人知道 device_id 即可
匿名冒充已绑定设备对话/对讲/领卡。

修复：缺 token 时查库，仅当该 device_id 在库中为 active 才拒绝；
unbound/未知设备仍放行（固件未绑定时本就匿名连入，配网引导需要）。

覆盖：
1. active 设备 + 无 token        → 拒绝（漏洞堵住）
2. active 设备 + 正确 device_token → 放行
3. unbound 设备 + 无 token       → 放行（配网不误杀）
4. 未知 device_id + 无 token     → 放行（配网不误杀）
5. 白名单 active + 无 token      → 放行
6. DB 异常                        → fail-open 放行（与既有降级策略一致）
"""

import asyncio
import os
import sys
import tempfile
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# 只测 _handle_auth（纯 header 解析 + 鉴权查库），与 ConnectionHandler / 模块装配无关。
# 这两个模块在模块级 import 会触发全部插件自动装配 + 一堆可选依赖（markitdown 等），
# 与被测路径无关；用空壳替换，避免本地测试环境被无关依赖阻塞。
_conn_stub = types.ModuleType("fuguoai_core.connection")
_conn_stub.ConnectionHandler = object
sys.modules.setdefault("fuguoai_core.connection", _conn_stub)
_modinit_stub = types.ModuleType("fuguoai_core.utils.modules_initialize")
_modinit_stub.initialize_modules = lambda *a, **k: {}
sys.modules.setdefault("fuguoai_core.utils.modules_initialize", _modinit_stub)

from fuguoai_core.websocket_server import WebSocketServer, AuthenticationError
from fuguoai_core.device_access import DeviceBindingStore
import fuguoai_core.device_access as da


class FakeHeaders:
    """模拟 websockets.Headers：_safe_headers 走 raw_items()，键保持原样。"""

    def __init__(self, mapping):
        self._items = list(mapping.items())

    def raw_items(self):
        return iter(self._items)


class FakeWS:
    def __init__(self, headers):
        self.request = types.SimpleNamespace(headers=FakeHeaders(headers))
        self.closed = False

    async def send(self, m):
        pass

    async def close(self):
        self.closed = True


class FakeServer:
    def __init__(self, allowed=None):
        self.auth_enable = False
        self.device_ws_auth_enable = True
        self.allowed_devices = allowed or set()
        self.device_ws_auth_allow_json = False
        self.auth = types.SimpleNamespace(
            verify_token=lambda *a, **k: False
        )


async def expect_allowed(srv, headers, label):
    await srv._handle_auth(FakeWS(headers))
    print(f"  PASS allow  - {label}")


async def expect_denied(srv, headers, label):
    try:
        await srv._handle_auth(FakeWS(headers))
    except AuthenticationError:
        print(f"  PASS deny   - {label}")
        return
    raise AssertionError(f"expected AuthenticationError: {label}")


async def main():
    FakeServer._handle_auth = WebSocketServer._handle_auth
    db = os.path.join(tempfile.mkdtemp(prefix="wsauth-"), "device_agent.db")
    store = DeviceBindingStore(db_path=db)
    da.DeviceBindingStore = lambda: store

    store.set_status("active1", "active", user_id="u1")
    store.issue_device_token("active1", "tok-good")
    store.set_status("unbound1", "unbound", user_id=None)

    srv = FakeServer()

    # 1. active + 无 token → 拒绝（核心漏洞）
    await expect_denied(srv, {"device-id": "active1"}, "active device, no token")

    # 2. active + 正确 token → 放行
    await expect_allowed(
        srv, {"device-id": "active1", "authorization": "Bearer tok-good"},
        "active device, valid token",
    )

    # 3. unbound + 无 token → 放行（配网不误杀）
    await expect_allowed(srv, {"device-id": "unbound1"}, "unbound device, no token")

    # 4. 未知 device_id + 无 token → 放行（首次配网不误杀）
    await expect_allowed(srv, {"device-id": "neverseen"}, "unknown device, no token")

    # 5. 白名单 active + 无 token → 放行
    srv_wl = FakeServer(allowed={"active1"})
    await expect_allowed(srv_wl, {"device-id": "active1"}, "allowlist active, no token")

    # 6. DB 异常 → fail-open 放行（降级策略）
    class BrokenStore:
        def _connect(self):
            raise RuntimeError("db down")

    da.DeviceBindingStore = lambda: BrokenStore()
    srv_broken = FakeServer()
    await expect_allowed(srv_broken, {"device-id": "active1"}, "db error fail-open")

    print("WS_AUTH_IMPERSONATION_OK")


if __name__ == "__main__":
    asyncio.run(main())
