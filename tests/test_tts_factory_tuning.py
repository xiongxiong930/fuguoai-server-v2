# -*- coding: utf-8 -*-
"""TTS 工厂：顶层通用调参必须注入 provider 子配置。

回归 12-14 段间卡顿：config 顶层写了 tts_segment_min_chars=45，但
provider 实例只拿到 config["TTS"][picked]，开关从未生效。
"""
import types

import fuguoai_core.utils.config_holder as config_holder
import fuguoai_core.utils.tts as ttsutil


def test_create_instance_injects_global_tts_tuning(monkeypatch):
    captured = {}

    class _FakeProvider:
        def __init__(self, spec, delete_audio_file):
            captured["spec"] = spec
            captured["delete"] = delete_audio_file

    monkeypatch.setattr(ttsutil.os.path, "exists", lambda *a, **k: True)
    monkeypatch.setattr(
        ttsutil.importlib,
        "import_module",
        lambda name: types.SimpleNamespace(TTSProvider=_FakeProvider),
    )
    monkeypatch.setattr(
        config_holder,
        "get_config",
        lambda: {
            "tts_segment_min_chars": 45,
            "tts_segment_max_chars": 45,
            "first_comma_boundary": True,
            "first_comma_min_seg": 4,
        },
    )

    spec = {"type": "tencent", "voice": 402001}
    inst = ttsutil.create_instance("tencent", spec, False)

    assert isinstance(inst, _FakeProvider)
    assert captured["spec"]["tts_segment_min_chars"] == 45
    assert captured["spec"]["first_comma_min_seg"] == 4
    # 不污染调用方原配置
    assert "tts_segment_min_chars" not in spec


def test_create_instance_provider_override_wins(monkeypatch):
    captured = {}

    class _FakeProvider:
        def __init__(self, spec, delete_audio_file):
            captured["spec"] = spec

    monkeypatch.setattr(ttsutil.os.path, "exists", lambda *a, **k: True)
    monkeypatch.setattr(
        ttsutil.importlib,
        "import_module",
        lambda name: types.SimpleNamespace(TTSProvider=_FakeProvider),
    )
    monkeypatch.setattr(
        config_holder,
        "get_config",
        lambda: {"tts_segment_min_chars": 45},
    )

    ttsutil.create_instance("aliyun", {"tts_segment_min_chars": 12}, False)
    assert captured["spec"]["tts_segment_min_chars"] == 12
