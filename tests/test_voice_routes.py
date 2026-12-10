# -*- coding: utf-8 -*-
"""按角色切换音色端点单测：白名单 / 归属校验 / preset 人格套用 / 热切。

api_guard / store / preset 全部 mock，不依赖真 JWT 或 DB。
"""
import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import fuguoai_core.api.voice_routes as vr


class _Req:
    def __init__(self, body=None, headers=None, query=None):
        self._body = body
        self.headers = headers or {}
        self.query = query or {}

    async def json(self):
        return self._body


@pytest.fixture
def base(monkeypatch):
    # 注入运行时配置真值（生产环境由 app 启动时 set_config 注入）：
    # router.default=aliyun → 实际生效 AliyunTTS，模拟 159 真值。
    import fuguoai_core.utils.config_holder as ch

    truth = {
        "selected_module": {"TTS": "router"},
        "TTS": {
            "router": {"default": "aliyun"},
            "AliyunTTS": {"voice": "longanqin_v3"},
            "TencentTTS": {"voice": 402001},
        },
    }
    monkeypatch.setattr(ch, "get_config", lambda: truth)
    monkeypatch.setattr(vr, "api_guard", lambda r: {"user_id": "U-1"})
    monkeypatch.setattr(
        vr, "DeviceBindingStore",
        lambda: type("B", (), {"list_all": lambda s: [{"device_id": "dev1", "user_id": "U-1"}]})(),
    )
    saved = {}

    class _Store:
        def put_config(self, did, fields, user_id=None):
            saved["did"] = did
            saved["fields"] = fields
            saved["user_id"] = user_id
            return {"updated_at": 12345}

    monkeypatch.setattr(vr, "get_agent_config_store", lambda: _Store())
    monkeypatch.setattr(vr, "_trigger_hot_reload", lambda did: {"hot_reload": True, "reconnect_required": False})
    return saved


def _body(resp):
    return json.loads(resp.body.decode())


def test_options_lists_aliyun_voices(base):
    resp = __import__("asyncio").run(vr.handle_get_options(_Req()))
    b = _body(resp)
    assert b["ok"] and b["provider"] == "AliyunTTS"
    ids = [v["id"] for v in b["voices"]]
    assert "longanqin_v3" in ids and "longhuhu_v3" in ids
    assert "longhuohuo_v3" not in ids  # 无权限音色不列


def test_options_lists_selectable_providers(base):
    """服务商下拉真值：配置里存在且可出声的都列出，含各自音色数量。"""
    resp = __import__("asyncio").run(vr.handle_get_options(_Req()))
    b = _body(resp)
    ids = [p["id"] for p in b["providers"]]
    assert ids == ["AliyunTTS", "TencentTTS"], ids  # fixture 配了这两家
    tc = [p for p in b["providers"] if p["id"] == "TencentTTS"][0]
    assert tc["default_voice"] == "402001" and tc["voice_count"] >= 30, tc


def test_options_with_provider_returns_that_catalog(base):
    """?provider= 切服务商时返回对应音色目录，不改实际生效 provider。"""
    resp = __import__("asyncio").run(vr.handle_get_options(_Req(query={"provider": "TencentTTS"})))
    b = _body(resp)
    assert b["provider"] == "TencentTTS", b
    assert b["effective_provider"] == "AliyunTTS", b
    assert b["default"] == "402001", b
    assert any(v["id"] == "402001" for v in b["voices"])
    assert not any(v["id"] == "longanqin_v3" for v in b["voices"])  # 不串阿里云音色


def test_options_rejects_unknown_provider(base):
    resp = __import__("asyncio").run(vr.handle_get_options(_Req(query={"provider": "BogusTTS"})))
    assert resp.status == 400
    assert "provider" in _body(resp)["error"]


def test_select_writes_provider_and_voice(base):
    resp = __import__("asyncio").run(vr.handle_select(_Req({"device_id": "dev1", "voice": "longlaoyi_v3"})))
    assert resp.status == 200
    b = _body(resp)
    assert b["voice"] == "longlaoyi_v3"
    assert base["fields"]["tts_provider"] == "AliyunTTS"
    assert base["fields"]["voice"] == "longlaoyi_v3"
    assert b["hot_reload"] is True


def test_select_writes_tencent_provider_and_voice(base):
    """设备级并行：可给设备写 TencentTTS + 腾讯音色，不影响全局默认。"""
    resp = __import__("asyncio").run(vr.handle_select(_Req({
        "device_id": "dev1", "tts_provider": "TencentTTS", "voice": "402002",
    })))
    assert resp.status == 200
    b = _body(resp)
    assert b["tts_provider"] == "TencentTTS" and b["voice"] == "402002"
    assert base["fields"]["tts_provider"] == "TencentTTS"
    assert base["fields"]["voice"] == "402002"


def test_select_rejects_unconfigured_provider(base):
    resp = __import__("asyncio").run(vr.handle_select(_Req({
        "device_id": "dev1", "tts_provider": "BogusTTS", "voice": "x",
    })))
    assert resp.status == 400
    assert "provider" in _body(resp)["error"]


def test_select_rejects_voice_not_allowed(base):
    resp = __import__("asyncio").run(vr.handle_select(_Req({"device_id": "dev1", "voice": "bogus"})))
    assert resp.status == 400
    assert "voice" in _body(resp)["error"]


def test_select_rejects_unowned_device(base):
    resp = __import__("asyncio").run(vr.handle_select(_Req({"device_id": "other", "voice": "longanhuan_v3"})))
    assert resp.status == 403


def test_select_with_preset_applies_persona_not_edge_voice(base, monkeypatch):
    monkeypatch.setattr(
        "fuguoai_core.utils.preset_store.preset_config",
        lambda pid: {
            "wakeup_words": "故事开场", "prompt": "你是故事精灵",
            "tts_provider": "EdgeTTS", "voice": "zh-CN-XiaoxiaoNeural",
            "speed": 0.9, "tone": "温柔", "dialect": "普通话",
        },
    )
    resp = __import__("asyncio").run(vr.handle_select(_Req({
        "device_id": "dev1", "voice": "longanhuan_v3", "preset_id": "storytelling",
    })))
    assert resp.status == 200
    f = base["fields"]
    assert f["voice"] == "longanhuan_v3"          # 阿里云音色未被 preset 的 Edge voice 覆盖
    assert f["tts_provider"] == "AliyunTTS"
    assert f["prompt"] == "你是故事精灵"
    assert "speed" not in f and "tone" in f
    assert f["active_preset"] == "storytelling"


def test_route_registration():
    src = open("fuguoai_core/api/voice_routes.py", encoding="utf-8").read()
    assert 'add_post("/api/v1/voice/select", handle_select)' in src
    assert 'add_get("/api/v1/voice/options", handle_get_options)' in src
