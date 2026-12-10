# -*- coding: utf-8 -*-
"""change_voice 语音切音色工具单测：中文映射 / 热切 / 持久化 / 安全拒绝。

不依赖真 LLM、真 JWT、真 DB：mock conn 与 agent_config_store。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import fuguoai_plugins.functions.change_voice as cv


class _TTS:
    def __init__(self, voice="longanqin_v3"):
        self.voice = voice


class _Conn:
    def __init__(self, voice="longanqin_v3", device_id="dev1"):
        self.tts = _TTS(voice)
        self.device_id = device_id


def test_resolve_dialect_and_voice():
    """中文方言/音色名 → voice id；含口语前缀与语气词。"""
    cases = {
        "换成四川话": "longanhuan_v3@四川话",
        "用东北话": "longanhuan_v3@东北话",
        "切换成广东话吧": "longanhuan_v3@广东话",
        "用琴琴说话": "longanqin_v3",
        "换成老铁": "longlaotie_v3",
        "longhuhu_v3": "longhuhu_v3",
    }
    for text, expected in cases.items():
        vid, label = cv.resolve_voice(text)
        assert vid == expected, (text, vid, label)
        assert label, (text, label)


def test_resolve_unsupported_dialect_rejects():
    """武汉话等不支持方言明确拒绝，不产生会静音的 voice id。"""
    vid, reason = cv.resolve_voice("换成武汉话")
    assert vid == ""
    assert "武汉话" in reason and "四川话" in reason
    vid, reason = cv.resolve_voice("随便什么阿猫阿狗")
    assert vid == "" and reason


def _patch_store(monkeypatch, saved):
    class _Store:
        def put_config(self, device_id, fields, user_id=None):
            saved["device_id"] = device_id
            saved["fields"] = fields
            return dict(fields)

    monkeypatch.setattr(
        "fuguoai_core.utils.agent_config_store.get_agent_config_store",
        lambda: _Store(),
    )


def test_change_voice_hot_and_persist(monkeypatch):
    """切方言：原地改 tts.voice + 持久化 tts_provider/voice。"""
    saved = {}
    _patch_store(monkeypatch, saved)
    conn = _Conn(voice="longanqin_v3")
    r = cv.change_voice(conn, "换成四川话")
    assert conn.tts.voice == "longanhuan_v3@四川话"
    assert saved["device_id"] == "dev1"
    assert saved["fields"]["tts_provider"] == "AliyunTTS"
    assert saved["fields"]["voice"] == "longanhuan_v3@四川话"
    assert r.action == cv.Action.RESPONSE
    assert "四川话" in r.response


def test_change_voice_noop_when_same(monkeypatch):
    """已是该音色：不热切，但仍确保配置落库（避免 router 模式漏写）。"""
    saved = {}
    _patch_store(monkeypatch, saved)
    conn = _Conn(voice="longanqin_v3")
    r = cv.change_voice(conn, "换成琴琴")
    assert conn.tts.voice == "longanqin_v3"
    assert saved["fields"]["voice"] == "longanqin_v3"
    assert "琴琴" in r.response


def test_change_voice_invalid_keeps_state(monkeypatch):
    """非法音色：不改 tts 不写库，回话解释。"""
    saved = {}
    _patch_store(monkeypatch, saved)
    conn = _Conn(voice="longanqin_v3")
    r = cv.change_voice(conn, "换成武汉话")
    assert conn.tts.voice == "longanqin_v3"
    assert not saved
    assert "武汉话" in r.response


def test_registered_as_system_ctl():
    """工具已注册为 SYSTEM_CTL（会注入 conn）。"""
    from fuguoai_plugins.register import ToolType, all_function_registry

    item = all_function_registry.get("change_voice")
    assert item is not None
    assert item.type == ToolType.SYSTEM_CTL


class _RouterLike:
    """模拟生产 router：自身无 voice，真正发声在 backends 子实例。"""

    def __init__(self, backend_voice="longanqin_v3"):
        self.backends = {"aliyun": _TTS(backend_voice), "tencent": _TTS("402001")}
        self.aliyun = self.backends["aliyun"]
        self._fallback_tts = self.backends["tencent"]


def test_change_voice_updates_router_backends(monkeypatch):
    """router 模式：必须改到子后端 voice，且即使 router 自身无 voice 也要写库。"""
    saved = {}
    _patch_store(monkeypatch, saved)
    router = _RouterLike(backend_voice="longanqin_v3")
    conn = _Conn()
    conn.tts = router

    r = cv.change_voice(conn, "换成四川话")
    assert router.aliyun.voice == "longanhuan_v3@四川话"
    # 兜底也同步，避免主/兜底音色打架
    assert router._fallback_tts.voice == "longanhuan_v3@四川话"
    assert saved["fields"]["voice"] == "longanhuan_v3@四川话"
    assert "四川话" in r.response


def test_detect_explicit_voice_command_hit():
    """明确的祈使切换命令应被识别（用户实测说过的说法全覆盖）。"""
    cases = [
        "换成四川话", "换安徽话。", "换山东话。", "换成河南话",
        "用东北话", "切换成广东话吧", "换成琴琴", "用老铁说话",
        "换成武汉话",  # 不支持方言也要短路，交给工具出解释性拒绝
    ]
    for q in cases:
        got = cv.detect_voice_change_command(q)
        assert got, (q, got)


def test_detect_explicit_voice_command_no_false_positive():
    """询问能力/裸音色名/长句/条件句不短路，避免误伤正常对话。"""
    cases = [
        "四川话",                    # 裸音色名，可能是回答别人问题
        "你会说四川话吗",            # 询问能力
        "你能换成什么方言",          # 询问可选范围
        "有哪些音色可以换",
        "刚才换成四川话的时候",      # 长句、回顾语境
        "我觉得四川话挺好听的",      # 陈述观点，无命令动词
        "四川话怎么说",              # 询问说法
        "换个笑话讲讲",              # 命令动词但目标不是音色
        "",
    ]
    for q in cases:
        got = cv.detect_voice_change_command(q)
        assert got is None, (q, got)
