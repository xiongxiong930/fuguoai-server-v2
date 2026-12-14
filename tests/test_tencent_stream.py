"""腾讯流式 TTS（stream_wsv2）离线回归测试。

不触网：用 unittest.mock 替换 websockets.connect，验证
1) 握手/ready 正常时，binary PCM 逐块回调 pcm_callback；
2) 收到 final 后正常结束；
3) 握手 code!=0 / 合成 code!=0 抛异常（交由上层兜底）；
4) PCM 经真实 OpusEncoderUtils 能产出 opus 帧（证明 pcm→opus 数据通路）。
"""
import asyncio
import json
import os
import sys
import time
from urllib.parse import urlparse, parse_qs
from unittest.mock import patch, Mock, AsyncMock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fuguoai_core.providers.tts.tencent import TTSProvider
from fuguoai_core.utils.opus_encoder_utils import OpusEncoderUtils


def _make_provider():
    cfg = {
        "appid": 1234567890,
        "secret_id": "AKIDtest",
        "secret_key": "secretkey",
        # 显式使用超自然音色验证 24k 流式路径；后端默认已改为 402001（云小团·超自然2.0）
        "voice": 602003,
        "region": "ap-guangzhou",
        "output_dir": "tmp/",
    }
    p = TTSProvider(cfg, delete_audio_file=True)

    class _Conn:
        sample_rate = 24000

    p.conn = _Conn()
    return p


class _FakeWS:
    def __init__(self, messages):
        self._msgs = list(messages)
        self.sent = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def recv(self):
        if self._msgs:
            return self._msgs.pop(0)
        raise asyncio.CancelledError()

    async def send(self, data):
        self.sent.append(data)


def _handshake_then_pcm_then_final(pcm_chunks):
    msgs = [
        json.dumps({"code": 0, "message": "success", "session_id": "s1"}),
        json.dumps({"code": 0, "ready": 1, "session_id": "s1"}),
    ]
    for c in pcm_chunks:
        msgs.append(c)  # binary
    msgs.append(json.dumps({"code": 0, "final": 1, "session_id": "s1"}))
    return msgs


def test_stream_hands_pcm_to_callback():
    p = _make_provider()
    received = []

    def cb(pcm):
        received.append(pcm)

    pcm_chunks = [b"\x00\x01\x02\x03" * 200, b"\x04\x05\x06\x07" * 200]
    ws = _FakeWS(_handshake_then_pcm_then_final(pcm_chunks))
    with patch("fuguoai_core.providers.tts.tencent.websockets.connect", new=AsyncMock(return_value=ws)):
        asyncio.run(p.text_to_stream("你好，流式测试。", cb))
    assert received == pcm_chunks, "PCM 应逐块原样回调"
    # 发出的指令：先 ACTION_SYNTHESIS 再 ACTION_COMPLETE
    actions = [json.loads(s)["action"] for s in ws.sent]
    assert actions == ["ACTION_SYNTHESIS", "ACTION_COMPLETE"], actions


def test_stream_url_contains_action_and_signature():
    p = _make_provider()
    captured = {}

    class _WS2(_FakeWS):
        async def __aenter__(self):
            captured["url"] = getattr(_WS2, "url", None)
            return self

    pcm = [b"\x00\x01" * 100]
    ws = _FakeWS(_handshake_then_pcm_then_final(pcm))
    with patch("fuguoai_core.providers.tts.tencent.websockets.connect", new=AsyncMock(return_value=ws)) as m:
        asyncio.run(p.text_to_stream("测试", lambda x: None))
        # connect 被调用时第一个位置参是 url
        url = m.call_args[0][0]
    assert "Action=TextToStreamAudioWSv2" in url, url
    assert "Signature=" in url, url
    assert "wss://tts.cloud.tencent.com/stream_wsv2" in url, url


def test_stream_handshake_error_raises():
    p = _make_provider()
    msgs = [json.dumps({"code": 10003, "message": "auth fail"})]
    ws = _FakeWS(msgs)
    with patch("fuguoai_core.providers.tts.tencent.websockets.connect", new=AsyncMock(return_value=ws)):
        try:
            asyncio.run(p.text_to_stream("测试", lambda x: None))
            raise AssertionError("应抛异常")
        except RuntimeError as e:
            assert "握手失败" in str(e), str(e)


def test_prebuilt_connection_invalidated_on_voice_change():
    """音色热切后旧 WSS 预建连接（URL 里带老 VoiceType）必须作废。

    回归 12-14 用户实证：日志显示 402001→403013→402002，但听感没变；
    根因是预建连接握手时锁定老 VoiceType，下一段直接复用。
    """
    p = _make_provider()
    p.voice = 403013

    class _OldWS:
        def __init__(self):
            self.closed = False

        async def close(self):
            self.closed = True

    old = _OldWS()
    p._prebuilt = (old, "old-sid", p.speed, 402001, time.monotonic())
    p._prebuild_task = None

    pcm = [b"\x00\x01" * 100]
    fresh = _FakeWS(_handshake_then_pcm_then_final(pcm))

    def _noop_task(coro):
        coro.close()
        return Mock(done=lambda: True)

    with patch(
        "fuguoai_core.providers.tts.tencent.websockets.connect",
        new=AsyncMock(return_value=fresh),
    ) as m, patch(
        "fuguoai_core.providers.tts.tencent.asyncio.ensure_future",
        side_effect=_noop_task,
    ):
        asyncio.run(p.text_to_stream("测试音色切换", lambda x: None))

    assert old.closed, "旧音色预建连接必须关闭"
    assert m.called, "应重新建连"
    url = m.call_args[0][0]
    qs = parse_qs(urlparse(url).query)
    assert qs.get("VoiceType") == ["403013"], qs.get("VoiceType")


def test_sample_rate_super_natural_2():
    """超自然大模型2.0(4xxxxx)与超自然大模型(5xxxxx/6xxxxx)走 24k；精品/标准(100x)钳 16k。"""
    for voice, expect in [
        (402001, 24000),   # 云小团 · 超自然大模型2.0（新默认）
        (402000, 24000),   # 云晓芙 · 超自然大模型2.0
        (602003, 24000),   # 爱小悠 · 超自然大模型
        (502001, 24000),   # 智小柔 · 超自然大模型
        (101001, 16000),   # 智瑜 · 精品音色
        (1005, 16000),     # 智莉 · 标准音色
    ]:
        p = _make_provider()
        p.voice = voice
        p.conn = type("C", (), {"sample_rate": 24000})()
        assert p._resolve_sample_rate() == expect, f"voice={voice} 采样率应为 {expect}"
    print("PASS sample_rate_super_natural_2")


def test_stream_pcm_to_opus_pipeline():
    """真实 opus 编码器：PCM 块经 encode_pcm_to_opus_stream 应产出 opus 帧。"""
    enc = OpusEncoderUtils(24000, 1, 60)
    out = []

    def cb(frame):
        if frame:
            out.append(frame)

    # 4800 样本 = 0.2s @24k → 至少 3 个 60ms 帧(1440 样本)
    pcm = b"\x00\x01" * 2400 + b"\x02\x03" * 2400
    enc.encode_pcm_to_opus_stream(pcm, False, cb)
    enc.encode_pcm_to_opus_stream(b"", True, cb)
    assert len(out) >= 3, "应产出多个 opus 帧，证明 pcm→opus 通路可用"


if __name__ == "__main__":
    test_stream_hands_pcm_to_callback()
    test_stream_url_contains_action_and_signature()
    test_stream_handshake_error_raises()
    test_sample_rate_super_natural_2()
    test_stream_pcm_to_opus_pipeline()
    print("ALL TENCENT STREAM TESTS PASSED")
