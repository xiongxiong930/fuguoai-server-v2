"""阿里云百炼 CosyVoice TTS provider（SSE 流式 PCM）。

配置（data/.config.yaml）：
  TTS:
    AliyunTTS:
      type: aliyun
      model: cosyvoice-v3-flash
      voice: longanqin_v3          # 设备级 overlay 可覆盖为其它阿里云音色
      sample_rate: 24000           # 阿里云 SSE 返回 PCM 的采样率（固定 24k）
      format: pcm
      # 密钥不写配置：优先 env FUGUOAI_ALIYUN_TTS_KEY / FUGUOAI_ALIYUN_TTS_WORKSPACE，
      # 否则读 data/.audition_secret.json（由部署从 sellbot .env 生成，600，不进 git）。

契约（与 tencent.py 同源）：
- text_to_stream：SSE 边收边回调 PCM；PCM 必须重采样到 conn.sample_rate 再回调，
  因 base 的 opus_encoder 按设备率建（否则变调/变速）。
- text_to_speak：一次性聚合所有 PCM 块返回（供提醒/非流式兜底路径）。
- 失败一律抛异常，由 base 的熔断 + 兜底机制处理，绝不静默返回空音频。
"""
import asyncio
import base64
import http.client
import json
import logging
import os
import threading
import time

from fuguoai_core.providers.tts.base import TTSProviderBase

logger = logging.getLogger(__name__)

_SECRET_PATH = "/opt/fuguoai-server/data/.audition_secret.json"
_DEFAULT_MODEL = "cosyvoice-v3-flash"
_DEFAULT_VOICE = "longanqin_v3"
_ALIYUN_SR = 24000  # SSE 返回 PCM 采样率

_secret_cache = None
_secret_lock = threading.Lock()


def _resample(pcm, src, dst):
    """重采样代理（惰性 import 便于单测注入，运行时代理到已验证实现）。"""
    from fuguoai_core.utils.voicemail_player import _resample_pcm

    return _resample_pcm(pcm, src, dst)


def _load_credential():
    """优先 env，否则 secret 文件；进程内缓存。返回 {key, workspace, region} 或 None。"""
    global _secret_cache
    if _secret_cache is not None:
        return _secret_cache
    with _secret_lock:
        if _secret_cache is not None:
            return _secret_cache
        key = (os.environ.get("FUGUOAI_ALIYUN_TTS_KEY") or "").strip()
        ws = (os.environ.get("FUGUOAI_ALIYUN_TTS_WORKSPACE") or "").strip()
        region = (os.environ.get("FUGUOAI_ALIYUN_TTS_REGION") or "beijing").strip()
        if not (key and ws):
            try:
                with open(_SECRET_PATH, encoding="utf-8") as f:
                    d = json.load(f)
                key = key or (d.get("key") or "").strip()
                ws = ws or (d.get("workspace") or "").strip()
                region = (d.get("region") or region or "beijing").strip()
            except Exception as e:
                logger.warning(f"[aliyun-tts] 密钥读取失败: {e}")
        _secret_cache = (
            {"key": key, "workspace": ws, "region": region} if (key and ws) else False
        )
        return _secret_cache if _secret_cache else None


class TTSProvider(TTSProviderBase):
    TTS_PARAM_CONFIG = []

    def __init__(self, config, delete_audio_file):
        super().__init__(config, delete_audio_file)
        self.model = (config.get("model") or _DEFAULT_MODEL).strip()
        raw_voice = config.get("private_voice") or config.get("voice") or _DEFAULT_VOICE
        self.voice = str(raw_voice).strip() or _DEFAULT_VOICE
        # 方言 instruct 在合成时从 self.voice 解析（见 _stream_sse），
        # 这样热切改 voice 后 instruction 同步更新，无需重建实例。
        self.instruction = None
        self.src_sample_rate = int(config.get("sample_rate", _ALIYUN_SR))
        # provider 返回原始 PCM；base 走 audio_bytes_to_data_stream(pcm) 直通
        self.audio_file_type = "pcm"
        self.credential = _load_credential()
        if self.credential is None:
            raise RuntimeError("AliyunTTS 密钥未配置（env 或 data/.audition_secret.json）")

    def _host(self):
        ws = self.credential["workspace"]
        region = self.credential.get("region") or "beijing"
        if region == "singapore":
            return f"{ws}.ap-southeast-1.maas.aliyuncs.com"
        return f"{ws}.cn-beijing.maas.aliyuncs.com"

    def _target_sr(self):
        return (
            int(self.conn.sample_rate)
            if self.conn and getattr(self.conn, "sample_rate", None)
            else self.src_sample_rate
        )

    def _resampled_cb(self, pcm_callback):
        """把 SSE 的 24k PCM 块重采样到设备率再回调；空块丢弃（末帧冲刷由 base 负责）。"""
        target = self._target_sr()
        if target == self.src_sample_rate:
            return pcm_callback

        def _cb(raw):
            if raw:
                pcm_callback(_resample(raw, self.src_sample_rate, target))

        return _cb

    def _stream_sse(self, text, on_chunk):
        """同步：开 SSE 连接，逐块 base64 解码 PCM 调 on_chunk(bytes)。失败抛异常。"""
        path = "/api/v1/services/audio/tts/SpeechSynthesizer"
        headers = {
            "Authorization": "Bearer " + self.credential["key"],
            "Content-Type": "application/json",
            "X-DashScope-SSE": "enable",
        }
        # 方言 instruct 在合成时解析：self.voice 保存原值（可含 @方言），
        # 热切改 voice 后下一轮合成自动生效，无需重建实例。
        try:
            from fuguoai_core.utils.aliyun_voices import split_voice

            api_voice, instruction = split_voice(self.voice)
        except Exception:  # noqa: BLE001
            api_voice, instruction = self.voice, None
        payload = {
            "model": self.model,
            "input": {
                "text": text,
                "voice": api_voice,
                "format": "pcm",
                "sample_rate": self.src_sample_rate,
            },
        }
        # 方言 instruct：仅当音色含 @方言 且方言受支持时传；字段名为 input.instruction。
        if instruction:
            payload["input"]["instruction"] = instruction
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        conn = http.client.HTTPSConnection(self._host(), timeout=30)
        got_audio = False
        try:
            conn.request("POST", path, body=body, headers=headers)
            resp = conn.getresponse()
            if resp.status != 200:
                detail = resp.read().decode(errors="replace")[:200]
                raise RuntimeError(f"AliyunTTS HTTP {resp.status}: {detail}")
            for raw in resp:
                line = raw.decode("utf-8", errors="replace").strip()
                if not line.startswith("data:"):
                    continue
                txt = line[5:].strip()
                if txt in ("", "[DONE]"):
                    continue
                try:
                    obj = json.loads(txt)
                except Exception:
                    continue
                out = obj.get("output") or {}
                fin = out.get("finish_reason")
                if fin and fin not in ("null", "stop"):
                    raise RuntimeError(f"AliyunTTS finish_reason={fin}: {str(out)[:200]}")
                audio = (out.get("audio") or {}).get("data")
                if audio:
                    pcm = base64.b64decode(audio)
                    if pcm:
                        got_audio = True
                        on_chunk(pcm)
        finally:
            conn.close()
        if not got_audio:
            raise RuntimeError("AliyunTTS 返回空音频")

    async def text_to_stream(self, text, pcm_callback, speed=None):
        """流式合成：SSE PCM → 重采样到设备率 → 回调。跑在 provider 线程，不阻塞事件循环。"""
        if not text or not text.strip():
            return None
        cb = self._resampled_cb(pcm_callback)
        await asyncio.to_thread(self._stream_sse, text, cb)
        return None

    async def text_to_speak(self, text, output_file, speed=None):
        """一次性合成：聚合所有 PCM 块；返回原始 device-rate PCM（audio_file_type=pcm）。"""
        if not text or not text.strip():
            return None
        chunks = []
        target = self._target_sr()

        def _collect(pcm):
            chunks.append(_resample(pcm, self.src_sample_rate, target) if target != self.src_sample_rate else pcm)

        await asyncio.to_thread(self._stream_sse, text, _collect)
        raw = b"".join(chunks)
        if output_file:
            with open(output_file, "wb") as f:
                f.write(raw)
            return None
        return raw
