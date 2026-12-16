# -*- coding: utf-8 -*-
"""交付闸门：配置写了 ≠ 实例生效。

12-14 段间卡顿的根因是顶层 `tts_segment_min_chars: 45` 从未注入 provider
实例，单测全绿、容器 healthy，但用户听感依旧卡。本测试用**真实 config.yaml +
真实 TTS 工厂 + 真实 provider 类**走一遍，断言实例属性上的生效值。

任何“配置写在 A 层、代码读 B 层”的错位都会在这里被拦住。
"""
import os
import sys

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import fuguoai_core.utils.config_holder as config_holder
import fuguoai_core.utils.tts as ttsutil
import fuguoai_core.providers.tts.aliyun as aliyun_provider

CONFIG_PATH = os.path.join(ROOT, "config.yaml")

# 顶层通用调参 → provider 实例属性名
_TUNING_ATTRS = {
    "tts_segment_min_chars": "tts_segment_min_chars",
    "tts_segment_max_chars": "tts_segment_max_chars",
    "first_comma_boundary": "first_comma_boundary",
    "first_comma_min_seg": "first_comma_min_seg",
}


def _load_config():
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def test_tts_tuning_actually_reaches_provider_instance(monkeypatch):
    cfg = _load_config()
    top = {k: cfg[k] for k in _TUNING_ATTRS if k in cfg}
    assert top, "config.yaml 顶层没有 TTS 调参，闸门失去基准"

    # 用真实配置喂给 config_holder，禁用工厂里的 import mock
    monkeypatch.setattr(config_holder, "get_config", lambda: cfg)
    # 闸门只验调参注入，不验密钥：给阿里云塞假凭证，避免本机无 secret 时
    # 构造函数在断言之前就抛 RuntimeError（12-14 首跑踩过，属测试基建非产品 bug）
    monkeypatch.setattr(
        aliyun_provider,
        "_load_credential",
        lambda: {"key": "gate-test", "workspace": "gate-test", "region": "beijing"},
    )

    tts_cfg = cfg.get("TTS") or {}
    for provider in ("TencentTTS", "AliyunTTS"):
        spec = tts_cfg.get(provider)
        if not isinstance(spec, dict):
            continue
        inst = ttsutil.create_instance(
            spec.get("type", provider.lower().replace("tts", "")),
            dict(spec),
            False,
        )
        for key, attr in _TUNING_ATTRS.items():
            if key not in top:
                continue
            actual = getattr(inst, attr, None)
            assert actual == top[key], (
                f"{provider}.{attr} 实际={actual!r} 期望={top[key]!r} "
                f"— 配置写了但没进实例（12-14 卡顿同型）"
            )


def test_template_segment_window_is_not_zero():
    """回归护栏：顶层合并窗口不能退回 0（0=短句逐段合成=段间卡顿）。"""
    cfg = _load_config()
    assert int(cfg.get("tts_segment_min_chars", 0)) > 0, (
        "tts_segment_min_chars=0 会导致长故事逐句合成、段间 1-3s 空档"
    )


def test_brandkb_similarity_gate_in_template():
    """回归护栏：BrandKB 检索必须带相似度门槛。

    12-16 和平里"总说唱歌"根因是模板/运行时 min_score=rel_gap=0.0，
    任意问候都强塞 top3，噪声条目被 LLM 当事实。模板要与两机运行时真值一致。
    """
    cfg = _load_config()
    bkb = cfg.get("BrandKB") or {}
    assert float(bkb.get("min_score", 0.0) or 0.0) >= 0.5, (
        "BrandKB.min_score 低于 0.5 会把弱相关条目塞进 prompt（12-16 唱歌误答同型）"
    )
    assert float(bkb.get("rel_gap", 0.0) or 0.0) > 0, (
        "BrandKB.rel_gap=0 会让陪跑噪声条目一起进入 top3"
    )
