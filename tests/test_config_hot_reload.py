"""设备配置热切（改音色免断线重连）单元测试。

覆盖：
1. 同 provider 音色/语速热切：原地更新 TTS 实例属性，不重建实例，hot_reload=True；
2. provider 切换（EdgeTTS→TencentTTS）：不硬切，诚实返回 reconnect_required=True；
3. 未绑定设备：跳过热切；
4. 兜底 TTS voice 同步 + speed 变更清预建连接槽；
5. registry.get_connection 取活跃连接 / 离线返回 None。

不依赖运行中的服务：直接构造最小 conn 对象（__new__ 绕过重构造）。
"""
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import patch, MagicMock
import importlib.abc
import importlib.machinery

sys.path.insert(0, "/Users/xiongxiong/WorkBuddy/2026-09-14-17-40-10/fuguoai-server-v2")

# 本地测试环境未装全 mcp 依赖（requirements 有 mcp==1.28.1），connection.py 顶层
# import 链会因此失败。用 finder 自动 stub 所有 mcp.* 模块——只测
# request_config_reload 的纯逻辑，不触碰 MCP 功能。生产环境 mcp 已装，不受影响。
class _McpStub(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    _STUB_PREFIXES = ("mcp", "markitdown", "pydub", "edge_tts", "cosyvoice")

    def find_spec(self, fullname, path=None, target=None):
        top = fullname.split(".")[0]
        if top in self._STUB_PREFIXES:
            return importlib.machinery.ModuleSpec(fullname, self)
        return None

    def create_module(self, spec):
        m = ModuleType(spec.name)
        m.__getattr__ = lambda attr: MagicMock()
        return m

    def exec_module(self, module):
        pass

sys.meta_path.insert(0, _McpStub())

# connection.py 顶层 auto_import_modules("fuguoai_plugins.functions") 会拉起全部插件
# （cnlunar/markitdown 等），本地测试环境未装全。patch 成 no-op：本测试不触碰插件。
import fuguoai_plugins.loadplugins as _lp
_lp.auto_import_modules = lambda *a, **k: None

from fuguoai_core.connection import ConnectionHandler


def _make_conn(device_id="dev_hotreload", selected="TencentTTS", voice=1001, speed=0):
    """构造最小连接对象：只填 request_config_reload 需要的字段。"""
    conn = ConnectionHandler.__new__(ConnectionHandler)
    conn.device_id = device_id
    base = {
        "selected_module": {"TTS": selected},
        "TTS": {selected: {"voice": 1001, "speed": 0, "volume": 0}},
        "prompt": "base prompt",
    }
    conn._base_config = base
    conn.config = __import__("copy").deepcopy(base)
    conn.common_config = base
    conn.tts = SimpleNamespace(
        voice=voice, speed=speed, volume=0,
        _fallback_tts=SimpleNamespace(voice=9999),
        _prebuilt=("fake_ws", "sid", 0, 9999999999),
    )
    conn.dialogue = SimpleNamespace(update_system_message=lambda p: None)
    conn.logger = SimpleNamespace(
        bind=lambda **kw: SimpleNamespace(info=lambda *a: None, warning=lambda *a: None)
    )
    return conn


def _overlay_voice(new_voice, provider="TencentTTS", speed=0):
    """模拟 apply_device_overlay：把设备新音色写进 new_cfg。"""
    def apply(cfg, device_id):
        cfg["selected_module"]["TTS"] = provider
        slot = cfg["TTS"].setdefault(provider, {})
        slot["voice"] = new_voice
        slot["speed"] = speed
    return apply


def test_same_provider_voice_hot_reload():
    conn = _make_conn(voice=1001)
    with patch("fuguoai_core.utils.agent_config_overlay.apply_device_overlay",
               _overlay_voice(1005)):
        r = conn.request_config_reload()
    assert r["applied"] is True
    assert r["hot_reload"] is True
    assert r["reconnect_required"] is False
    assert conn.tts.voice == 1005, conn.tts.voice
    assert "voice 1001→1005" in r["reason"]
    # 兜底同步
    assert conn.tts._fallback_tts.voice == 1005
    print("PASS same_provider_voice_hot_reload")


def test_speed_change_clears_prebuilt():
    conn = _make_conn(voice=1001, speed=0)
    with patch("fuguoai_core.utils.agent_config_overlay.apply_device_overlay",
               _overlay_voice(1001, speed=1)):
        r = conn.request_config_reload()
    assert conn.tts.speed == 1
    assert conn.tts._prebuilt is None, "speed 变更后预建连接槽必须清空"
    assert "speed 0→1" in r["reason"]
    print("PASS speed_change_clears_prebuilt")


def test_provider_switch_requires_reconnect():
    conn = _make_conn(voice=1001, selected="EdgeTTS")
    # 基线 provider 是 EdgeTTS（_base_config/self.config 均为 EdgeTTS），overlay 切成 TencentTTS
    conn._base_config["selected_module"]["TTS"] = "EdgeTTS"
    conn._base_config["TTS"]["EdgeTTS"] = {"voice": "zh-CN-XiaoxiaoNeural", "speed": 0, "volume": 0}
    conn.config = __import__("copy").deepcopy(conn._base_config)
    with patch("fuguoai_core.utils.agent_config_overlay.apply_device_overlay",
               _overlay_voice(1005, provider="TencentTTS")):
        r = conn.request_config_reload()
    assert r["applied"] is True
    assert r["hot_reload"] is False
    assert r["reconnect_required"] is True
    assert conn.tts.voice == 1001, "provider 切换不应原地改动实例属性"
    print("PASS provider_switch_requires_reconnect")


def test_voice_type_mismatch_requires_reconnect():
    # 基线 voice 是字符串（Edge 风格），overlay 给数字 → 不能原地赋值，标记需重连
    conn = _make_conn(voice="zh-CN-XiaoxiaoNeural", selected="TencentTTS")
    conn.tts.voice = "zh-CN-XiaoxiaoNeural"
    with patch("fuguoai_core.utils.agent_config_overlay.apply_device_overlay",
               _overlay_voice(1005)):
        r = conn.request_config_reload()
    assert r["hot_reload"] is False
    assert r["reconnect_required"] is True
    assert conn.tts.voice == "zh-CN-XiaoxiaoNeural", "类型不匹配不应原地改 voice"
    print("PASS voice_type_mismatch_requires_reconnect")


def test_no_device_id_skips():
    conn = _make_conn(device_id="")
    r = conn.request_config_reload()
    assert r["hot_reload"] is False
    assert "未绑定" in r["reason"]
    print("PASS no_device_id_skips")


def test_overlay_failure_degrades():
    conn = _make_conn(voice=1001)
    def boom(cfg, did):
        raise RuntimeError("store down")
    with patch("fuguoai_core.utils.agent_config_overlay.apply_device_overlay", boom):
        r = conn.request_config_reload()
    assert r["applied"] is False
    assert "失败" in r["reason"]
    print("PASS overlay_failure_degrades")


def test_registry_get_connection():
    from fuguoai_core.utils.connection_registry import get_connection_registry
    reg = get_connection_registry()
    did = "dev_registry_probe"
    sentinel = SimpleNamespace(voice=1001)
    reg.mark_online(did, "sess-1")
    reg.register_send(did, "sess-1", lambda: sentinel)
    got = reg.get_connection(did)
    assert got is sentinel, got
    reg.unregister_send(did, "sess-1")
    reg.mark_offline(did, "sess-1")
    assert reg.get_connection(did) is None
    print("PASS registry_get_connection")


def test_api_trigger_offline_and_online():
    from fuguoai_core.api.agent_config_routes import _trigger_hot_reload
    # 离线：hot_reload=False, reconnect_required=True
    with patch("fuguoai_core.utils.connection_registry.get_connection_registry") as g:
        g.return_value.get_connection.return_value = None
        r = _trigger_hot_reload("dev_x")
        assert r["hot_reload"] is False and r["reconnect_required"] is True, r
    # 在线：透传 conn 的热切结果
    with patch("fuguoai_core.utils.connection_registry.get_connection_registry") as g:
        conn = MagicMock()
        conn.request_config_reload.return_value = {
            "hot_reload": True, "reconnect_required": False, "reason": "已热切: voice 1001→1005"}
        g.return_value.get_connection.return_value = conn
        r = _trigger_hot_reload("dev_x")
        assert r["hot_reload"] is True and r["reconnect_required"] is False, r
    print("PASS api_trigger_offline_and_online")


if __name__ == "__main__":
    test_same_provider_voice_hot_reload()
    test_speed_change_clears_prebuilt()
    test_provider_switch_requires_reconnect()
    test_voice_type_mismatch_requires_reconnect()
    test_no_device_id_skips()
    test_overlay_failure_degrades()
    test_registry_get_connection()
    test_api_trigger_offline_and_online()
    print("ALL CONFIG-HOT-RELOAD TESTS PASSED")
