# -*- coding: utf-8 -*-
"""声纹额度耗尽熔断验证（不触网）。

验证：
- 首次 FailedOperation.UserHasNoFreeAmount → 熔断置位，ERROR 一次；
- 冷却期内 identify_speaker 不再调用腾讯云 API；
- TTL 到点自动放行，成功则恢复正常；
- 非额度错误不熔断；cooldown=0 保持旧行为。
"""
import os
import sys
import time
import asyncio
import tempfile
import shutil

_TMP = tempfile.mkdtemp(prefix="vp_breaker_")
os.environ["FUGUOAI_DATA_DIR"] = _TMP

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import fuguoai_core.utils.voiceprint_provider as vp_mod  # noqa: E402
from fuguoai_core.utils.voiceprint_provider import VoiceprintProvider  # noqa: E402

PASS = 0
QUOTA_ERR = IOError(
    "API错误 FailedOperation.UserHasNoFreeAmount: "
    "The account has no free amount, please recharge."
)


def ok(msg):
    global PASS
    PASS += 1
    print(f"  ✓ {msg}")


class FakeCloud:
    def __init__(self, err=None):
        self.calls = []
        self.err = err

    async def call(self, action, params, timeout_s=10.0):
        self.calls.append(action)
        if self.err is not None:
            raise self.err
        return {
            "Data": {
                "VerifyTops": [
                    {"Score": "85", "SpeakerId": "爸爸", "VoicePrintId": "vp_1"}
                ]
            }
        }


def _make_provider(fake, cooldown=60):
    cfg = {
        "provider": "tencent",
        "secret_id": "AKID_MOCK",
        "secret_key": "MOCK_SECRET",
        "group_id": "fuguoai_family_01",
        "similarity_threshold": 70,
        "quota_error_cooldown_seconds": cooldown,
        # 本测试只验证熔断逻辑；单成员仍允许识别，隔离"最小候选门槛"变量
        "min_speakers_for_identify": 1,
    }
    p = VoiceprintProvider(cfg)
    p.speakers = [{"voiceprint_id": "vp_1", "name": "爸爸", "created_at": "t"}]
    p._call = fake.call.__get__(p, VoiceprintProvider)
    return p


def test_quota_breaker_skips_api():
    fake = FakeCloud(err=QUOTA_ERR)
    p = _make_provider(fake)
    assert asyncio.run(p.identify_speaker(b"WAV", "s1")) is None
    assert fake.calls == ["VoicePrintGroupVerify"]
    st = p.quota_breaker_status()
    assert st["enabled"] is True and st["active"] is True
    assert 0 < st["remaining_seconds"] <= 60

    # 冷却期内第二轮直接短路，不再触网
    assert asyncio.run(p.identify_speaker(b"WAV", "s2")) is None
    assert fake.calls == ["VoicePrintGroupVerify"], "冷却期内不应再次调用腾讯云"
    ok("额度耗尽首次熔断 + 冷却期内零 API 调用")


def test_ttl_expiry_recovers():
    fake = FakeCloud(err=QUOTA_ERR)
    p = _make_provider(fake)
    asyncio.run(p.identify_speaker(b"WAV", "s1"))
    assert p.quota_breaker_status()["active"] is True

    # 直接把熔断时间推到过去，模拟 TTL 到点
    p._quota_breaker_until = time.monotonic() - 0.01
    fake.err = None
    name = asyncio.run(p.identify_speaker(b"WAV", "s2"))
    assert name == "爸爸"
    assert fake.calls == ["VoicePrintGroupVerify", "VoicePrintGroupVerify"]
    assert p.quota_breaker_status()["active"] is False
    ok("TTL 到点自动放行，成功后恢复识别")


def test_non_quota_error_does_not_break():
    fake = FakeCloud(err=IOError("API错误 InternalError: boom"))
    p = _make_provider(fake)
    assert asyncio.run(p.identify_speaker(b"WAV", "s1")) is None
    assert asyncio.run(p.identify_speaker(b"WAV", "s2")) is None
    assert len(fake.calls) == 2, "非额度错误不应熔断"
    assert p.quota_breaker_status()["active"] is False
    ok("非额度错误不熔断，仍逐轮调用")


def test_cooldown_zero_keeps_legacy_behavior():
    fake = FakeCloud(err=QUOTA_ERR)
    p = _make_provider(fake, cooldown=0)
    assert asyncio.run(p.identify_speaker(b"WAV", "s1")) is None
    assert asyncio.run(p.identify_speaker(b"WAV", "s2")) is None
    assert len(fake.calls) == 2
    st = p.quota_breaker_status()
    assert st["enabled"] is False and st["active"] is False
    ok("cooldown=0 显式关闭熔断，保持旧行为")


def test_quota_detection():
    assert vp_mod.VoiceprintProvider._is_quota_error_code(
        "FailedOperation.UserHasNoFreeAmount"
    )
    assert vp_mod.VoiceprintProvider._is_quota_error_text(str(QUOTA_ERR))
    assert not vp_mod.VoiceprintProvider._is_quota_error_text(
        "API错误 InternalError: boom"
    )
    ok("额度错误识别：精确码 + 文本兜底，不误伤非额度错误")


def main():
    print("=== 声纹额度熔断验证 ===")
    try:
        test_quota_detection()
        test_quota_breaker_skips_api()
        test_ttl_expiry_recovers()
        test_non_quota_error_does_not_break()
        test_cooldown_zero_keeps_legacy_behavior()
    except AssertionError as e:
        print(f"\nFAIL ❌ (after {PASS} checks): {e}")
        return 1
    except Exception as e:  # noqa: BLE001
        print(f"\nERROR ❌ (after {PASS} checks): {type(e).__name__}: {e}")
        return 1
    finally:
        shutil.rmtree(_TMP, ignore_errors=True)
    print(f"\nALL {PASS} CHECKS PASS ✅ (voiceprint quota breaker)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
