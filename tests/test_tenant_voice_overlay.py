"""租户级默认音色回归：设备覆盖 > 租户默认 > 全局默认，主小程序零影响。"""
import copy

import pytest

from fuguoai_core.utils import tenant_voice_overlay as tv

BASE = {
    "selected_module": {"TTS": "TencentTTS"},
    "TTS": {"TencentTTS": {"voice": "402001"}},  # 全局默认
}


def _patch(monkeypatch, tid="hepingli", default_voice="402002", has_override=False):
    monkeypatch.setattr(
        "fuguoai_core.utils.brand_kb.resolve_tenant_id", lambda c, d: tid
    )
    monkeypatch.setattr(tv, "_tenant_default_voice", lambda t: default_voice if t == tid else "")
    monkeypatch.setattr(tv, "_device_has_voice_override", lambda d: has_override)


def test_tenant_default_applied(monkeypatch):
    """非 default 租户、无设备覆盖 → 写入租户默认音色。"""
    _patch(monkeypatch)
    cfg = copy.deepcopy(BASE)
    written = tv.apply_tenant_voice_default(cfg, "f8newdevice")
    assert written == "402002"
    assert cfg["TTS"]["TencentTTS"]["voice"] == "402002"


def test_device_override_wins(monkeypatch):
    """设备已有主动音色 → 租户默认不得改写。"""
    _patch(monkeypatch, has_override=True)
    cfg = copy.deepcopy(BASE)
    cfg["TTS"]["TencentTTS"]["voice"] = "403013"
    written = tv.apply_tenant_voice_default(cfg, "f8userdevice")
    assert written == ""
    assert cfg["TTS"]["TencentTTS"]["voice"] == "403013"


def test_default_tenant_untouched(monkeypatch):
    """default 租户（主小程序）零影响。"""
    _patch(monkeypatch, tid="default")
    cfg = copy.deepcopy(BASE)
    written = tv.apply_tenant_voice_default(cfg, "f8mainapp")
    assert written == ""
    assert cfg["TTS"]["TencentTTS"]["voice"] == "402001"


def test_no_tenant_config_untouched(monkeypatch):
    """租户没配 default_voice → 回落全局，零影响。"""
    _patch(monkeypatch, default_voice="")
    cfg = copy.deepcopy(BASE)
    written = tv.apply_tenant_voice_default(cfg, "f8newdevice")
    assert written == ""
    assert cfg["TTS"]["TencentTTS"]["voice"] == "402001"


def test_invalid_voice_skipped(monkeypatch):
    """租户配了非法音色 → 跳过，不污染配置。"""
    _patch(monkeypatch, default_voice="999999")
    cfg = copy.deepcopy(BASE)
    written = tv.apply_tenant_voice_default(cfg, "f8newdevice")
    assert written == ""
    assert cfg["TTS"]["TencentTTS"]["voice"] == "402001"


def test_provider_mismatch_skipped(monkeypatch):
    """当前 provider 是阿里云但租户默认配了腾讯 ID → 跳过防串味。"""
    _patch(monkeypatch, default_voice="402002")
    cfg = {
        "selected_module": {"TTS": "AliyunTTS"},
        "TTS": {"AliyunTTS": {"voice": "longanhuan_v3"}},
    }
    written = tv.apply_tenant_voice_default(cfg, "f8newdevice")
    assert written == ""
    assert cfg["TTS"]["AliyunTTS"]["voice"] == "longanhuan_v3"


def test_voice_allowed_real_truth():
    """合法音色判断接生产真值：402002 是腾讯合法音色。"""
    assert tv._voice_allowed("TencentTTS", "402002") is True
    assert tv._voice_allowed("TencentTTS", "999999") is False
