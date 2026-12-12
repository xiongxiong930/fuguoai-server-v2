#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""阿里云 TTS SSE 连接复用回归测试（WHA103-C3 播放停顿修复，2026-12-11）。

根因：旧版每段合成都 HTTPSConnection() 新建连接 + close()，跨地域到阿里云
每段吃一次 TCP+TLS 握手，长故事十几段累计成设备侧可见的段间静默（报告模式 C）。

锁定契约：
  1. 同实例跨段复用同一连接（不再每段新建）
  2. 连接被服务端关闭/半开（BrokenPipe 等）→ 重建并重试一次，音频成功送达
  3. 业务错误（HTTP 非 200 / finish_reason 异常）→ 不重试，直接抛
  4. 已下发部分音频后连接断 → 不重试（避免重复音频）
"""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
if "/opt/fuguoai-server" not in sys.path:
    sys.path.insert(0, "/opt/fuguoai-server")

from fuguoai_core.providers.tts import aliyun

# 本机无密钥文件：mock 掉加载，避免构造 provider 时抛 RuntimeError
aliyun._load_credential = lambda: {"key": "fake", "workspace": "fakews", "region": "beijing"}

_results = []


def check(name, cond, detail=""):
    _results.append((name, cond, detail))
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f"  -- {detail}" if detail else ""))


class FakeConn:
    """假 HTTPS 连接：记录实例序号，request 时按脚本抛错或返回 SSE 流。"""

    _seq = 0

    def __init__(self, host, timeout=30):
        FakeConn._seq += 1
        self.no = FakeConn._seq
        self.closed = False
        self.request_count = 0
        self.script = None  # 由外部注入：每次 request 返回 (status, lines) 或抛异常

    def request(self, method, path, body, headers):
        self.request_count += 1
        return None

    def getresponse(self):
        action = self.script(self.request_count) if self.script else (200, [])
        if isinstance(action, Exception):
            raise action
        status, lines = action
        return FakeResp(status, lines)

    def close(self):
        self.closed = True


class FakeResp:
    def __init__(self, status, lines):
        self.status = status
        self._lines = lines

    def __iter__(self):
        return iter(self._lines)

    def read(self):
        return b""


def make_provider(conn_factory):
    p = aliyun.TTSProvider(config={"voice": "longanqin_v3"}, delete_audio_file=True)
    p.credential = {"key": "fake", "workspace": "fakews", "region": "beijing"}
    p._sse_conn = None

    def new_conn():
        # 模拟真实 _new_sse_conn 的「建连并登记」语义
        c = conn_factory()
        p._sse_conn = c
        return c

    p._new_sse_conn = new_conn
    return p


def ok_action():
    return 200, [b'data: {"output": {"audio": {"data": "cGNtMA=="}}, "finish_reason": "stop"}', b"data: [DONE]"]


def test_reuse_same_conn_across_segments():
    FakeConn._seq = 0
    created = []

    def factory():
        c = FakeConn("h")
        c.script = lambda n: ok_action()
        created.append(c)
        return c

    p = make_provider(factory)
    p._stream_sse("第一段", lambda x: None)
    p._stream_sse("第二段", lambda x: None)
    p._stream_sse("第三段", lambda x: None)
    check("跨3段只建1条连接", len(created) == 1, f"实际建连 {len(created)} 次")
    check("该连接被复用3次", created[0].request_count == 3, f"实际 request {created[0].request_count} 次")


def test_rebuild_retry_on_connection_broken():
    FakeConn._seq = 0
    created = []

    def factory():
        c = FakeConn("h")
        created.append(c)
        # 第1条连接首次 request 抛 BrokenPipe
        if len(created) == 1:
            c.script = lambda n: BrokenPipeError("closed") if n == 1 else ok_action()
        else:
            c.script = lambda n: ok_action()
        return c

    p = make_provider(factory)
    got = []
    p._stream_sse("测试重建", got.append)
    check("连接断裂后自动重建", len(created) == 2, f"实际建连 {len(created)} 次")
    check("重建后音频成功送达", got == [b"pcm0"], f"实际 {got}")
    check("旧连接已关闭", created[0].closed is True)


def test_business_error_no_retry():
    FakeConn._seq = 0
    created = []

    def factory():
        c = FakeConn("h")
        created.append(c)
        c.script = lambda n: (429, [b'{"error":"rate limit"}'])
        return c

    p = make_provider(factory)
    raised = False
    try:
        p._stream_sse("业务错误", lambda x: None)
    except RuntimeError as e:
        raised = "HTTP 429" in str(e)
    check("业务错误(HTTP 429)抛出", raised)
    check("业务错误不重试", len(created) == 1, f"实际建连 {len(created)} 次")


def test_no_retry_after_partial_audio():
    """已下发部分音频后连接断 → 不重建重试，避免重复音频。"""
    FakeConn._seq = 0
    created = []

    def factory():
        c = FakeConn("h")
        created.append(c)
        # 先给一段音频，再抛连接断
        c.script = lambda n: ok_action() if n == 1 else BrokenPipeError("broken after audio")
        return c

    # 用能触发"先发音频再断"的脚本：自定义 _stream_once 序列
    p = make_provider(factory)
    got = []

    orig = p._stream_once

    def flaky(conn, path, body, headers, on_chunk):
        on_chunk(b"partial")
        raise aliyun._SSEConnectionBroken("broken", got_audio=True)

    p._stream_once = flaky
    raised = False
    try:
        p._stream_sse("部分音频后断", got.append)
    except RuntimeError:
        raised = True
    check("已发音频后连接断则抛错", raised)
    check("已发音频后不重建重试", len(created) == 1, f"实际建连 {len(created)} 次")
    check("无重复音频", got == [b"partial"], f"实际 {got}")


def main():
    test_reuse_same_conn_across_segments()
    test_rebuild_retry_on_connection_broken()
    test_business_error_no_retry()
    test_no_retry_after_partial_audio()
    failed = [r for r in _results if not r[1]]
    print()
    if failed:
        print(f"FAIL {len(failed)}/{len(_results)}:")
        for name, _, detail in failed:
            print(f"  - {name}  {detail}")
        sys.exit(1)
    print(f"OK all {len(_results)} passed")


if __name__ == "__main__":
    main()
