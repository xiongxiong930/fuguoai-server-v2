# -*- coding: utf-8 -*-
"""AliyunTTS provider 单测：密钥读取 / 音色透传 / SSE 解析 / 率对齐 / 兜底接线。

不真打阿里云：mock http.client.HTTPSConnection 与 _resample_pcm。
用 asyncio.run 同步包装，不依赖 pytest-asyncio（本机未装）。
"""
import asyncio
import base64
import json
import pytest

import fuguoai_core.providers.tts.aliyun as aliyun_mod


def _sse_lines(chunks, finish="stop"):
    lines = []
    for pcm in chunks:
        obj = {"output": {"audio": {"data": base64.b64encode(pcm).decode()}}}
        lines.append("data:" + json.dumps(obj))
    lines.append("data:" + json.dumps({"output": {"finish_reason": finish}}))
    lines.append("data:[DONE]")
    return [ln.encode() for ln in lines]


class _FakeResp:
    def __init__(self, lines, status=200):
        self.status = status
        self._lines = lines

    def read(self):
        return b""

    def __iter__(self):
        return iter(self._lines)


class _FakeConn:
    def __init__(self, resp):
        self._resp = resp
        self.closed = False
        self.sent = None

    def request(self, method, path, body, headers):
        self.sent = (path, body, headers)

    def getresponse(self):
        return self._resp

    def close(self):
        self.closed = True


class _Conn:
    def __init__(self, sr):
        self.sample_rate = sr


@pytest.fixture
def cred(monkeypatch):
    monkeypatch.setattr(aliyun_mod, "_secret_cache", None)
    monkeypatch.setattr(
        aliyun_mod, "_load_credential",
        lambda: {"key": "sk-test", "workspace": "ws-test", "region": "beijing"},
    )


def test_credential_from_env(monkeypatch, tmp_path):
    monkeypatch.setattr(aliyun_mod, "_secret_cache", None)
    monkeypatch.setenv("FUGUOAI_ALIYUN_TTS_KEY", "sk-env")
    monkeypatch.setenv("FUGUOAI_ALIYUN_TTS_WORKSPACE", "ws-env")
    monkeypatch.setattr(aliyun_mod, "_SECRET_PATH", str(tmp_path / "none.json"))
    got = aliyun_mod._load_credential()
    assert got["key"] == "sk-env" and got["workspace"] == "ws-env"
    monkeypatch.setenv("FUGUOAI_ALIYUN_TTS_KEY", "sk-changed")
    assert aliyun_mod._load_credential()["key"] == "sk-env"  # 缓存命中


def test_credential_from_secret_file(monkeypatch, tmp_path):
    monkeypatch.setattr(aliyun_mod, "_secret_cache", None)
    monkeypatch.delenv("FUGUOAI_ALIYUN_TTS_KEY", raising=False)
    monkeypatch.delenv("FUGUOAI_ALIYUN_TTS_WORKSPACE", raising=False)
    p = tmp_path / "secret.json"
    p.write_text(json.dumps({"key": "sk-file", "workspace": "ws-file", "region": "beijing"}))
    monkeypatch.setattr(aliyun_mod, "_SECRET_PATH", str(p))
    got = aliyun_mod._load_credential()
    assert got["key"] == "sk-file" and got["workspace"] == "ws-file"


def test_text_to_stream_decodes_sse_and_resamples(cred, monkeypatch):
    monkeypatch.setattr(aliyun_mod, "_resample", lambda pcm, src, dst: b"R" + pcm)
    p = aliyun_mod.TTSProvider(
        {"model": "cosyvoice-v3-flash", "voice": "longanqin_v3", "sample_rate": 24000},
        delete_audio_file=True,
    )
    p.conn = _Conn(16000)  # 需重采样
    seen = {}

    def _make(host, timeout):
        seen["conn"] = _FakeConn(_FakeResp(_sse_lines([b"\x01\x02", b"\x03\x04"])))
        return seen["conn"]

    monkeypatch.setattr(aliyun_mod.http.client, "HTTPSConnection", _make)
    got = []
    asyncio.run(p.text_to_stream("你好", lambda b: got.append(b)))
    assert got == [b"R\x01\x02", b"R\x03\x04"]
    assert seen["conn"].closed is True
    body = json.loads(seen["conn"].sent[1])
    assert body["model"] == "cosyvoice-v3-flash"
    assert body["input"]["voice"] == "longanqin_v3"
    assert body["input"]["sample_rate"] == 24000
    assert seen["conn"].sent[2]["X-DashScope-SSE"] == "enable"


def test_text_to_stream_no_resample_when_rate_matches(cred, monkeypatch):
    def _should_not_call(*a, **k):
        raise AssertionError("不应重采样")

    monkeypatch.setattr(aliyun_mod, "_resample", _should_not_call)
    p = aliyun_mod.TTSProvider({"voice": "longanhuan_v3"}, delete_audio_file=True)
    p.conn = _Conn(24000)
    seen = {}

    def _make(host, timeout):
        seen["conn"] = _FakeConn(_FakeResp(_sse_lines([b"\xaa\xbb"])))
        return seen["conn"]

    monkeypatch.setattr(aliyun_mod.http.client, "HTTPSConnection", _make)
    got = []
    asyncio.run(p.text_to_stream("hi", lambda b: got.append(b)))
    assert got == [b"\xaa\xbb"]


def test_text_to_speak_aggregates_pcm(cred, monkeypatch):
    monkeypatch.setattr(aliyun_mod, "_resample", lambda pcm, src, dst: pcm)
    p = aliyun_mod.TTSProvider({"voice": "longlaoyi_v3"}, delete_audio_file=True)
    p.conn = _Conn(24000)

    def _make(host, timeout):
        return _FakeConn(_FakeResp(_sse_lines([b"aa", b"bb", b"cc"])))

    monkeypatch.setattr(aliyun_mod.http.client, "HTTPSConnection", _make)
    raw = asyncio.run(p.text_to_speak("测试", None))
    assert raw == b"aabbcc"
    assert p.audio_file_type == "pcm"


def test_empty_audio_raises(cred, monkeypatch):
    p = aliyun_mod.TTSProvider({"voice": "longanhuan_v3"}, delete_audio_file=True)
    p.conn = _Conn(24000)

    def _make(host, timeout):
        return _FakeConn(_FakeResp(_sse_lines([])))

    monkeypatch.setattr(aliyun_mod.http.client, "HTTPSConnection", _make)
    with pytest.raises(RuntimeError, match="空音频"):
        asyncio.run(p.text_to_stream("你好", lambda b: None))


def test_error_finish_raises(cred, monkeypatch):
    p = aliyun_mod.TTSProvider({"voice": "longanhuan_v3"}, delete_audio_file=True)
    p.conn = _Conn(24000)

    def _make(host, timeout):
        return _FakeConn(_FakeResp(_sse_lines([b"\xaa"], finish="error")))

    monkeypatch.setattr(aliyun_mod.http.client, "HTTPSConnection", _make)
    with pytest.raises(RuntimeError, match="finish_reason=error"):
        asyncio.run(p.text_to_stream("你好", lambda b: None))


def test_router_has_aliyun_backend_wiring():
    src = open("fuguoai_core/providers/tts/router.py", encoding="utf-8").read()
    assert 'self.aliyun = self._tts_factory.create_instance("aliyun", ali_cfg, da)' in src
    assert 'self.backends["aliyun"] = self.aliyun' in src
    assert "self.aliyun._fallback_tts = self.tencent" in src


def test_split_voice_dialect():
    """方言 voice ID 解析：支持方言出 instruction，未支持方言安全回落。"""
    from fuguoai_core.utils.aliyun_voices import split_voice, VOICES

    voice, ins = split_voice("longanhuan_v3@四川话")
    assert voice == "longanhuan_v3" and ins == "请用四川话表达。"
    voice, ins = split_voice("longanqin_v3")
    assert voice == "longanqin_v3" and ins is None
    # 未支持方言（武汉话）不传 instruction，避免 HTTP400 静音
    voice, ins = split_voice("longanhuan_v3@武汉话")
    assert voice == "longanhuan_v3" and ins is None
    # 白名单里 8 种方言都有 instruction
    for vid in [k for k in VOICES if "@" in k]:
        _, dialect = vid.split("@", 1)
        assert split_voice(vid)[1] == "请用%s表达。" % dialect


def test_dialect_instruction_in_payload(cred, monkeypatch):
    """方言音色合成时，payload 里 voice 是裸音色 + instruction 字段。"""
    monkeypatch.setattr(aliyun_mod, "_resample", lambda pcm, src, dst: pcm)
    p = aliyun_mod.TTSProvider(
        {"model": "cosyvoice-v3-flash", "voice": "longanhuan_v3@四川话", "sample_rate": 24000},
        delete_audio_file=True,
    )
    p.conn = _Conn(24000)
    seen = {}

    def _make(host, timeout):
        seen["conn"] = _FakeConn(_FakeResp(_sse_lines([b"\x01\x02"])))
        return seen["conn"]

    monkeypatch.setattr(aliyun_mod.http.client, "HTTPSConnection", _make)
    asyncio.run(p.text_to_stream("你好", lambda b: None))
    body = json.loads(seen["conn"].sent[1])
    assert body["input"]["voice"] == "longanhuan_v3"
    assert body["input"]["instruction"] == "请用四川话表达。"

    # 热切 voice 后下一轮合成 instruction 同步更新（不重建实例）
    p.voice = "longanhuan_v3@东北话"
    seen = {}
    asyncio.run(p.text_to_stream("你好", lambda b: None))
    body = json.loads(seen["conn"].sent[1])
    assert body["input"]["instruction"] == "请用东北话表达。"
