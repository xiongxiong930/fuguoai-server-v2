# -*- coding: utf-8 -*-
"""回归：裸 PCM 走 audio_bytes_to_data_stream 必须直通，不经 pydub。

背景（2026-12-11 设备侧报告）：阿里云 CosyVoice 返回裸 PCM，
audio_file_type='pcm'。旧实现把 file_type='pcm' 交给 pydub
AudioSegment.from_file(format='pcm')，抛 KeyError:'sample_width'，
主 TTS 连抛 5 次（0.4s 退避）再走兜底，同一句文本被 put 多次 →
设备收到 6 次 sentence_start、音频断档 6.7s（"说着说着停了"）。
"""
import pytest

from fuguoai_core.utils import util


def test_pcm_bytes_passthrough_no_sample_width_error():
    sr = 24000
    frame = int(sr * util.FRAME_MS / 1000) * util.SAMPLE_WIDTH
    pcm = bytes((i % 256) for i in range(frame * 3))

    out = []
    util.audio_bytes_to_data_stream(pcm, "pcm", False, out.append, sample_rate=sr)

    assert b"".join(out) == pcm, "PCM 直通应逐字节一致"
    assert len(out) == 3


def test_pcm_bytes_encoded_to_opus_frames():
    sr = 24000
    frame = int(sr * util.FRAME_MS / 1000) * util.SAMPLE_WIDTH
    pcm = bytes((i % 200) for i in range(frame * 2))

    out = []
    util.audio_bytes_to_data_stream(pcm, "pcm", True, out.append, sample_rate=sr)

    assert len(out) == 2, "两帧 PCM 应产出两个 opus 包"
    assert all(isinstance(f, bytes) and len(f) > 0 for f in out)
