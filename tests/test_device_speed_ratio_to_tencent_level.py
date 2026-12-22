# -*- coding: utf-8 -*-
"""设备级 speed 倍率→腾讯档位换算（2026-12-23 两板语速不一致治本修复）。

病灶：c330 设备级 agent_config.speed=1.0（倍率语义，1.0=原速），覆盖层
_tts_params 把它直接透传给腾讯 config.speed；而腾讯官方 Speed 是档位语义
[-2,6]（档位 1 = 1.2x），导致 c330 实际以 1.2x 说话。d960 无 speed，走默认
档位 0（1.0x）。同样硬件/固件/音色，语速差 20%。设备侧报告误判为「内容长度
随机」，因设备侧拿不到后端 speed 真值。

腾讯官方映射点（已在 test_tts_speed_chain_evolution.py 顶部 4 来源查证固化）：
  -2→0.6x / -1→0.8x / 0→1.0x / 1→1.2x / 2→1.5x / 6→2.5x
官方 Speed 可保留 2 位小数，故档位是连续量，映射点之间分段线性插值。

只锁设备级覆盖层这一条路径；角色档案 per-call speed 与全局 config.speed
本就是档位语义、不经过本换算，由 test_tts_speed_chain_evolution.py 保护。
"""
import pytest

from fuguoai_core.utils.agent_config_overlay import (
    tencent_speed_from_ratio,
    _tts_params,
    apply_device_overlay,
)


class _Store:
    def __init__(self, row):
        self._row = row

    def get_config(self, device_id):
        return self._row


# ── ① 官方映射点精确命中 ────────────────────────────────────────
@pytest.mark.parametrize(
    "ratio, level",
    [
        (0.6, -2.0),
        (0.8, -1.0),
        (1.0, 0.0),   # 核心：原速=档位 0，不是被腾讯当 1.2x 的 1.0
        (1.2, 1.0),
        (1.5, 2.0),
        (2.5, 6.0),
    ],
)
def test_official_mapping_points(ratio, level):
    assert tencent_speed_from_ratio(ratio) == level


# ── ② 核心回归：1.0 = 原速 ──────────────────────────────────────
def test_ratio_one_is_normal_speed():
    """c330 病灶：1.0 必须换算成档位 0，绝不能透传 1.0（腾讯当 1.2x）。"""
    assert tencent_speed_from_ratio(1.0) == 0.0
    assert tencent_speed_from_ratio(1.0) != 1.0


# ── ③ 映射点间分段线性插值 ──────────────────────────────────────
def test_interpolation_between_points():
    assert tencent_speed_from_ratio(1.1) == 0.5   # 1.0→0 与 1.2→1 中点
    assert tencent_speed_from_ratio(2.0) == 4.0   # 1.5→2 与 2.5→6 中点
    assert tencent_speed_from_ratio(1.25) == 1.17  # 1.2→1 与 1.5→2 段，1+0.05/0.3


# ── ④ 点外钳到端点 + 非法回落 ──────────────────────────────────
def test_clamp_and_invalid():
    assert tencent_speed_from_ratio(0.5) == -2.0  # API 下限 0.5 < 官方最低 0.6
    assert tencent_speed_from_ratio(0.3) == -2.0
    assert tencent_speed_from_ratio(None) == 0.0
    assert tencent_speed_from_ratio("abc") == 0.0
    assert tencent_speed_from_ratio("1.2") == 1.0  # 字符串数字可解析


# ── ⑤ _tts_params：腾讯换算，Edge/Ali 量纲不变 ────────────────
def test_tts_params_tencent_converts():
    assert _tts_params("TencentTTS", 1.0, None) == {"speed": 0.0}
    assert _tts_params("TencentTTS", 1.2, None) == {"speed": 1.0}
    assert _tts_params("TencentTTS", 0.8, None) == {"speed": -1.0}


def test_tts_params_other_providers_unchanged():
    """Edge/Ali 本来就是倍率语义，不得被腾讯换算误伤。"""
    assert _tts_params("EdgeTTS", 1.0, None) == {"rate": 0}
    assert _tts_params("AliyunTTS", 1.0, None) == {"speech_rate": 0}
    assert _tts_params("TencentTTS", None, 0.5) == {"volume": 5.0}


# ── ⑥ 端到端 overlay：两台设备语速归一 ────────────────────────
def test_overlay_c330_and_d960_same_speed(monkeypatch):
    """c330(speed=1.0) 与 d960(无 speed) 最终都落到腾讯档位 0。"""
    from fuguoai_core.utils import agent_config_overlay as ao

    def run(row):
        monkeypatch.setattr(ao, "get_agent_config_store", lambda: _Store(row))
        cfg = {"selected_module": {"TTS": "TencentTTS"}, "TTS": {"TencentTTS": {}}}
        return apply_device_overlay(cfg, "dev")

    c330 = run({"tts_provider": "TencentTTS", "speed": 1.0})
    d960 = run({"tts_provider": "TencentTTS"})

    assert c330["TTS"]["TencentTTS"]["speed"] == 0.0
    # d960 无 speed → 覆盖层不写该键 → TTSProvider 走 config.get("speed","0")=0
    assert d960["TTS"]["TencentTTS"].get("speed", 0) == 0
