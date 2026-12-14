# -*- coding: utf-8 -*-
"""change_voice 语音切音色工具单测：中文映射 / 热切 / 持久化 / 安全拒绝。

不依赖真 LLM、真 JWT、真 DB：mock conn 与 agent_config_store。
"""
import copy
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


def test_resolve_tencent_voice_returns_int():
    """腾讯 VoiceType 必须是 int，字符串数字也要归一化。"""
    vid, label = cv.resolve_voice("换成云小团", "TencentTTS")
    assert vid == 402001 and isinstance(vid, int)
    vid, label = cv.resolve_voice("402000", "TencentTTS")
    assert vid == 402000 and isinstance(vid, int)


def test_tencent_rejects_dialect_with_provider_hint():
    """腾讯租户不再提示方言名，只列腾讯可用音色。"""
    vid, reason = cv.resolve_voice("换成四川话", "TencentTTS")
    assert vid == ""
    assert "腾讯云" in reason and "方言" in reason and "四川话" in reason
    assert "云小朵" in reason and "方言名或音色名" not in reason
    vid, reason = cv.resolve_voice("云小阳", "TencentTTS")
    assert vid == "" and "云小朵" in reason and "方言名或音色名" not in reason


def test_overlay_tencent_prompt_has_no_dialect_promise(monkeypatch):
    """设备 overlay 给腾讯租户写清音色边界，LLM 不再凭工具描述列方言。"""
    from fuguoai_core.utils.agent_config_overlay import apply_device_overlay

    class _Store:
        def get_config(self, device_id):
            return {"tts_provider": "TencentTTS", "prompt": "我是和和"}

    monkeypatch.setattr(
        "fuguoai_core.utils.agent_config_overlay.get_agent_config_store",
        lambda: _Store(),
    )
    cfg = {"selected_module": {"TTS": "TencentTTS"}, "prompt": "base"}
    out = apply_device_overlay(cfg, "dev1")
    assert "腾讯云音色" in out["prompt"]
    assert "不支持四川话" in out["prompt"]
    assert "云小朵" in out["prompt"]


def test_change_voice_tencent_keeps_provider(monkeypatch):
    """腾讯租户口头换音色：不静默切到阿里云，voice 保持数字 int。"""
    saved = {}
    _patch_store(monkeypatch, saved)
    conn = _Conn(voice=402001)
    conn.config = {"selected_module": {"TTS": "TencentTTS"}}
    r = cv.change_voice(conn, "换成云大围")
    assert conn.tts.voice == 402002 and isinstance(conn.tts.voice, int)
    assert saved["fields"]["tts_provider"] == "TencentTTS"
    assert saved["fields"]["voice"] == 402002
    assert "云大围" in r.response


def test_change_voice_invalidates_prebuilt_connection(monkeypatch):
    """换音色必须作废腾讯预建 WSS 槽：VoiceType 锁在旧连接 URL 里。"""
    saved = {}
    _patch_store(monkeypatch, saved)
    conn = _Conn(voice=402001)
    conn.config = {"selected_module": {"TTS": "TencentTTS"}}
    conn.tts._prebuilt = ("old-ws", "old-sid", 0.0, 402001, 0.0)

    cv.change_voice(conn, "换成云大围")
    assert conn.tts.voice == 402002
    assert conn.tts._prebuilt is None


def test_detect_tencent_voice_by_current_provider():
    """云小璇/男生/小女孩儿只在腾讯有效；短路必须按设备 provider 解析。"""
    assert cv.detect_voice_change_command("换成云小璇", "TencentTTS") == "云小璇"
    assert cv.detect_voice_change_command("换个男生", "TencentTTS") == "男生"
    assert cv.detect_voice_change_command("换个小女孩儿", "TencentTTS") == "小女孩儿"
    # 不传 provider 时按阿里解析，腾讯别名不该短路（避免误切）
    assert cv.detect_voice_change_command("换成云小璇") is None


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
        self.backends = {"aliyun": _TTS(backend_voice), "tencent": _TTS(402001)}
        self.aliyun = self.backends["aliyun"]
        self._fallback_tts = self.backends["tencent"]


def test_change_voice_updates_router_backends(monkeypatch):
    """router 模式：主用阿里云子后端同步字符串音色，兜底腾讯保持数字。

    回归 12-11 播放停顿：若把 longanhuan_v3@四川话 写进兜底 TencentTTS.voice，
    主用偶发空音频转兜底时请求 VoiceType=<字符串> → 腾讯云报 int64 类型错误 → 整句静音。
    """
    saved = {}
    _patch_store(monkeypatch, saved)
    router = _RouterLike(backend_voice="longanqin_v3")
    conn = _Conn()
    conn.tts = router

    r = cv.change_voice(conn, "换成四川话")
    assert router.aliyun.voice == "longanhuan_v3@四川话"
    # 兜底(腾讯)必须是数字，绝不能同步阿里云字符串音色
    assert isinstance(router._fallback_tts.voice, int)
    assert router._fallback_tts.voice == 402001
    assert saved["fields"]["voice"] == "longanhuan_v3@四川话"
    assert "四川话" in r.response


def test_change_voice_numeric_voice_syncs_to_fallback(monkeypatch):
    """数字音色(腾讯可识别)仍同步到兜底，避免主/兜底音色打架。"""
    saved = {}
    _patch_store(monkeypatch, saved)
    router = _RouterLike(backend_voice="longanqin_v3")
    router._fallback_tts.voice = "1005"
    conn = _Conn()
    conn.tts = router

    # mock 一个返回纯数字的 resolve_voice
    monkeypatch.setattr(cv, "resolve_voice", lambda name, provider="AliyunTTS": ("1005", "数字音色"))
    cv.change_voice(conn, "1005")
    assert router._fallback_tts.voice == 1005
    assert isinstance(router._fallback_tts.voice, int)


def test_resolve_provider_only_when_runtime_enabled(monkeypatch):
    """「换成阿里云/腾讯」只在运行时确实启用该 provider 时识别。"""
    monkeypatch.setattr(
        "fuguoai_core.utils.tts_truth.selectable_providers",
        lambda: [
            {"id": "AliyunTTS", "name": "阿里云百炼"},
            {"id": "TencentTTS", "name": "腾讯云语音合成"},
        ],
    )
    assert cv.resolve_provider("换成阿里云") == ("AliyunTTS", "阿里云百炼")
    assert cv.resolve_provider("用腾讯云吧") == ("TencentTTS", "腾讯云语音合成")
    assert cv.resolve_provider("换成微软") == ("", "")


def test_change_voice_provider_switch_hot_reload(monkeypatch):
    """口头切服务商：写库 + request_config_reload 热切，不直接断连。"""
    saved = {}
    _patch_store(monkeypatch, saved)
    monkeypatch.setattr(
        cv, "resolve_provider", lambda text: ("AliyunTTS", "阿里云百炼")
    )
    monkeypatch.setattr(
        cv, "_default_voice_for_provider", lambda p: ("longanqin_v3", "琴琴")
    )
    conn = _Conn(voice=402001)
    conn.config = {"selected_module": {"TTS": "TencentTTS"}}
    conn.request_config_reload = lambda: {
        "hot_reload": True,
        "reconnect_required": False,
        "reason": "TTS 服务商变更(TencentTTS→AliyunTTS)，已原地重建引擎，下一段生效",
    }

    r = cv.change_voice(conn, "换成阿里云")
    assert saved["fields"]["tts_provider"] == "AliyunTTS"
    assert saved["fields"]["voice"] == "longanqin_v3"
    assert "下一段生效" in r.response
    assert "琴琴" in r.response
    # 服务商切换交给 request_config_reload 原地重建，不在这里改旧实例 voice
    assert conn.tts.voice == 402001


def test_change_voice_provider_noop_when_same(monkeypatch):
    """已经是该服务商：不写库、不重建，明确回话。"""
    saved = {}
    _patch_store(monkeypatch, saved)
    monkeypatch.setattr(
        cv, "resolve_provider", lambda text: ("TencentTTS", "腾讯云语音合成")
    )
    conn = _Conn(voice=402001)
    conn.config = {"selected_module": {"TTS": "TencentTTS"}}
    r = cv.change_voice(conn, "换成腾讯")
    assert not saved
    assert "当前已经使用" in r.response


def test_detect_provider_command_short_circuit(monkeypatch):
    """服务商切换也走确定性短路，不依赖 LLM 是否愿意调工具。"""
    monkeypatch.setattr(
        cv, "resolve_provider", lambda text: ("AliyunTTS", "阿里云百炼")
        if "阿里" in text else ("", "")
    )
    for query in ("换成阿里云。", "用阿里云说话"):
        got = cv.detect_voice_change_command(query)
        assert got and cv.resolve_provider(got)[0] == "AliyunTTS", (query, got)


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


def test_config_reload_voice_type_change_applies(monkeypatch):
    """小程序改音色：字符串/数字类型变化也要原地生效，不再误报需重连。"""
    # 本机缺 markitdown 等可选插件依赖；connection 导入时只用到 auto_import_modules
    # 的副作用，测试里关掉它即可覆盖 request_config_reload 本身。
    import fuguoai_plugins.loadplugins as loadplugins

    monkeypatch.setattr(loadplugins, "auto_import_modules", lambda *args, **kwargs: None)
    from fuguoai_core.connection import ConnectionHandler

    class _Store:
        def get_config(self, device_id):
            return {"tts_provider": "TencentTTS", "voice": 402000}

    monkeypatch.setattr(
        "fuguoai_core.utils.agent_config_overlay.get_agent_config_store",
        lambda: _Store(),
    )

    class _Log:
        def bind(self, **kwargs):
            return self

        def info(self, *args, **kwargs):
            pass

        def warning(self, *args, **kwargs):
            pass

    fake = object.__new__(ConnectionHandler)
    fake.device_id = "dev1"
    base = {
        "selected_module": {"TTS": "TencentTTS"},
        "TTS": {"TencentTTS": {"voice": 1005}},
        "prompt": "hi",
    }
    fake._base_config = copy.deepcopy(base)
    fake.config = copy.deepcopy(base)
    fake.logger = _Log()
    fake.dialogue = None
    tts = _TTS(1005)
    tts.backends = {"tencent": tts}
    tts._fallback_tts = None
    fake.tts = tts

    r = ConnectionHandler.request_config_reload(fake)
    assert r["hot_reload"] is True
    assert r["reconnect_required"] is False
    assert tts.voice == 402000
    assert isinstance(tts.voice, int)
