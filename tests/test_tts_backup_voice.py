# -*- coding: utf-8 -*-
"""兜底 TTS 音色继承验证（默认 402001 超自然 + 设备数字 VoiceType 透传）。"""
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import yaml  # noqa: E402

import fuguoai_core.utils.modules_initialize as mi  # noqa: E402


class _FakePrimary:
    def __init__(self):
        self._fallback_tts = None


class _FakeBackup:
    pass


def _cfg(primary_name, primary_voice):
    return {
        "TTS": {
            primary_name: {"type": "flowtts", "voice": primary_voice},
            "TencentTTS": {"type": "tencent", "voice": 402001, "secret_id": "x"},
        }
    }


def test_default_voice_matches_miniprogram_list():
    """后端默认音色必须是超自然大模型2.0 的 402001（云小团），自然度高于 100x 精品音色。"""
    with open(os.path.join(ROOT, "config.yaml"), encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh)
    assert cfg["TTS"]["TencentTTS"]["voice"] == 402001


def test_backup_inherits_numeric_device_voice(monkeypatch):
    """设备选数字 VoiceType 1001 → 兜底 TencentTTS 也用 1001，不改全局配置。"""
    cfg = _cfg("FlowTTS", "1001")
    built = []

    def fake_create(ttype, block, delete):
        built.append((ttype, dict(block)))
        return _FakeBackup()

    monkeypatch.setattr(mi.tts, "create_instance", fake_create)
    primary = _FakePrimary()
    mi._mount_backup_tts(primary, cfg, "FlowTTS")

    assert primary._fallback_tts is not None
    assert len(built) == 1
    ttype, block = built[0]
    assert ttype == "tencent"
    assert block["voice"] == 1001
    assert cfg["TTS"]["TencentTTS"]["voice"] == 402001, "不得污染全局配置段"


def test_backup_edge_string_uses_global_default(monkeypatch):
    """Edge 字符串音色无法直译腾讯 VoiceType → 兜底用全局默认 402001。"""
    cfg = _cfg("EdgeTTS", "zh-CN-XiaoxiaoNeural")
    built = []

    def fake_create(ttype, block, delete):
        built.append((ttype, dict(block)))
        return _FakeBackup()

    monkeypatch.setattr(mi.tts, "create_instance", fake_create)
    primary = _FakePrimary()
    mi._mount_backup_tts(primary, cfg, "EdgeTTS")

    assert primary._fallback_tts is not None
    assert built[0][1]["voice"] == 402001


def test_backup_skipped_when_primary_is_backup(monkeypatch):
    """主用本身就是 TencentTTS 时不重复挂兜底。"""
    cfg = {"TTS": {"TencentTTS": {"type": "tencent", "voice": 402001}}}
    monkeypatch.setattr(mi.tts, "create_instance", lambda *a: _FakeBackup())
    primary = _FakePrimary()
    mi._mount_backup_tts(primary, cfg, "TencentTTS")
    assert primary._fallback_tts is None
