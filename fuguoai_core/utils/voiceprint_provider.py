"""
复果声纹识别提供器（腾讯云「说话人识别」）

对接腾讯云 ASR 产品族下的「说话人识别」接口：
- VoicePrintEnroll    注册（1:1 登记一条声纹，返回 VoicePrintId + SpeakerNick）
- VoicePrintGroupVerify  1:N 验证（单调用，指定 GroupId + TopN，返回打分 TopN 列表）
- VoicePrintDelete    删除（按 VoicePrintId）

复用与腾讯 ASR 完全相同的 TC3-HMAC-SHA256 手写签名与接入点
（asr.tencentcloudapi.com / 2019-06-14 / ap-shanghai / service=asr），
零额外基础设施（你已在用腾讯 ASR）。

设计要点：
- 配置块 `voiceprint: {provider: tencent, secret_id, secret_key, group_id,
  similarity_threshold}`，缺密钥则优雅禁用，不影响主对话链路；
- 1:N 走 VoicePrintGroupVerify（官方接口，非自遍历 Verify）：取 Score 最高且
  >= 阈值者，Score 为 0~100 字符串（官方建议 70 分以上为同一人）；
- 说话人登记（注册）经 admin HTTP 接口触发，registry 落盘
  $FUGUOAI_DATA_DIR/voiceprint_registry.json（group_id -> [{voiceprint_id, name}]）；
- 全程 aiohttp 异步驱动，模块不依赖同步 requests（演进 R2 不变式）；
- 所有网络异常降级为「禁用 / 返回 None / 返回错误」，不冻结事件循环；
- 额度耗尽（FailedOperation.UserHasNoFreeAmount）触发进程级 TTL 熔断：首次 ERROR，
  冷却期直接跳过 API，避免每轮对话重试同一失败调用；TTL 到点自动放行一次再判定。
"""

import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Optional, Dict, List

import aiohttp
from fuguoai_config.logger import setup_logging

TAG = __name__
logger = setup_logging()

# 腾讯云接入点（与腾讯 ASR 完全一致）
_VP_API_URL = "https://asr.tencentcloudapi.com"
_VP_API_VERSION = "2019-06-14"
_VP_SERVICE = "asr"
_VP_REGION = "ap-shanghai"
_VP_HOST = "asr.tencentcloudapi.com"

# 注册表落盘位置（与 schedule_mirror_store 等一致使用 FUGUOAI_DATA_DIR）
_DATA_DIR = os.environ.get("FUGUOAI_DATA_DIR", "/opt/fuguoai-server/data")
_REGISTRY_PATH = os.path.join(_DATA_DIR, "voiceprint_registry.json")

# 多用户/多家庭隔离：腾讯云 GroupId 是注册时自定义的分组名（仅字母/下划线，
# ≤128 字符，一个 group 最多 20 人，无需预先创建）。按 user_id 派生独立 group，
# 云端 1:N 天然不跨用户；每个 group 一个 provider 单例 + 独立注册表文件，
# 复用 key=(secret,key,group_id) 的缓存，零并发竞态。默认关闭以兼容存量单 group。
def derive_group_id(base_group: str, user_id: str) -> str:
    """按用户派生腾讯云合法 GroupId；user_id 为空返回 base（存量默认组）。"""
    base = str(base_group or "").strip()
    uid = str(user_id or "").strip()
    if not uid:
        return base
    suffix = "u" + hashlib.sha1(uid.encode("utf-8")).hexdigest()[:12]
    # 保留 base 原样以维持前缀可辨识（现网 base 含数字，腾讯云实际接受）；
    # 仅剔除空白与非法符号，≤128。派生部分恒为字母数字。
    clean_base = re.sub(r"[^A-Za-z0-9_]", "_", base)[:100]
    return f"{clean_base}_{suffix}" if clean_base else suffix


def registry_path_for(group_id: str, base_group: str = "") -> str:
    """默认组仍用历史文件名（兼容存量）；派生组用独立文件。"""
    if not group_id or group_id == base_group:
        return _REGISTRY_PATH
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", str(group_id))[:80]
    return os.path.join(_DATA_DIR, f"voiceprint_registry_{safe}.json")


# device_id → user_id 归属缓存（多租户识别侧需要：设备握手只有 device_id）。
# TTL 缓存避免每轮查 SQLite；绑定关系极少变更，60s 足够。
_device_owner_cache: Dict[str, tuple] = {}
_device_owner_lock = threading.Lock()
_DEVICE_OWNER_TTL = 60.0


def get_user_for_device(device_id: str) -> str:
    """从 device_binding 查设备归属 user_id；查不到返回空（退化默认组）。"""
    dev = str(device_id or "").strip()
    if not dev:
        return ""
    now = time.monotonic()
    with _device_owner_lock:
        cached = _device_owner_cache.get(dev)
        if cached and now - cached[1] < _DEVICE_OWNER_TTL:
            return cached[0]
    uid = ""
    try:
        db_path = os.path.join(_DATA_DIR, "device_agent.db")
        conn = sqlite3.connect(db_path, timeout=3.0)
        try:
            row = conn.execute(
                "SELECT user_id FROM device_binding WHERE device_id=? LIMIT 1", (dev,)
            ).fetchone()
            uid = str(row[0]) if row and row[0] else ""
        finally:
            conn.close()
    except Exception as e:
        logger.bind(tag=TAG).debug(f"设备归属查询失败(退化默认组): {e}")
        uid = ""
    with _device_owner_lock:
        _device_owner_cache[dev] = (uid, now)
    return uid

# 腾讯云账号额度耗尽后，同一轮对话会每轮重试同一个失败 API（canary 真设备日志实证）。
# 这里做进程级 TTL 熔断：首次错误保留 ERROR 可观测，冷却期内直接跳过 API，
# 避免刷屏 + 无谓 HTTPS 往返。TTL 到点自动放行一次，失败则重新熔断。
_DEFAULT_QUOTA_COOLDOWN_SECONDS = 3600.0
_QUOTA_ERROR_CODES = {"FailedOperation.UserHasNoFreeAmount"}

# 腾讯云「声音复刻」(VoiceClone) 接入点：TRTC 产品族，独立于说话人识别(asr)。
# 复用同一 secret_id/secret_key 即可调用（你已在用腾讯 ASR/说话人识别）。
_TRTCC_API_URL = "https://trtc.tencentcloudapi.com"
_TRTCC_API_VERSION = "2019-07-22"
_TRTCC_SERVICE = "trtc"
_TRTCC_HOST = "trtc.tencentcloudapi.com"

# 单例缓存：按 (secret_id, secret_key, group_id) 复用 provider 实例
_provider_cache: Dict[tuple, "VoiceprintProvider"] = {}
_provider_cache_lock = threading.Lock()


class VoiceprintProvider:
    """腾讯云说话人识别提供器。"""

    def __init__(self, config: dict):
        self.provider = config.get("provider", "tencent")
        self.secret_id = config.get("secret_id")
        self.secret_key = config.get("secret_key")
        self.group_id = config.get("group_id")
        # 多租户：base_group 是配置里的默认组；若 group_id 已按用户派生，则注册表
        # 落到独立文件，默认组仍用历史文件（兼容存量）。
        self.base_group = str(config.get("base_group") or self.group_id or "")
        self.registry_path = registry_path_for(self.group_id, self.base_group)
        # Score 为 0~100，官方建议 70 分以上为同一人；可在 config 调低以更宽容
        self.similarity_threshold = float(config.get("similarity_threshold", 70.0))
        self.enabled = bool(self.secret_id and self.secret_key and self.group_id)
        # 1:N 最小候选数门槛：单成员组做 1:N 时唯一候选必被返回，过阈值即把任意
        # 说话人认成该成员（159 "开口叫爸爸"根因之一）。默认 2 = 单成员跳过识别；
        # <=1 关闭门槛（恢复旧行为）。可配置，兼容存量单成员组。
        try:
            _min = int(config.get("min_speakers_for_identify", 2))
        except (TypeError, ValueError):
            _min = 2
        self.min_speakers_for_identify = max(1, _min)

        # 额度耗尽熔断（进程级，provider 是单例，状态天然进程内共享）。
        # quota_error_cooldown_seconds <= 0 表示显式关闭熔断，保持旧行为。
        try:
            _cooldown = float(config.get(
                "quota_error_cooldown_seconds", _DEFAULT_QUOTA_COOLDOWN_SECONDS
            ))
        except (TypeError, ValueError):
            _cooldown = _DEFAULT_QUOTA_COOLDOWN_SECONDS
        self.quota_error_cooldown_seconds = max(0.0, _cooldown)
        self._quota_breaker_until = 0.0
        self._quota_breaker_reason = ""
        self._quota_breaker_lock = threading.Lock()

        # 音色克隆（声音复刻 VoiceClone）开关与 TRTC 依赖。
        # 复用同一 secret_id/secret_key；额外需要 TRTC SdkAppId。
        # 默认关闭：不影响声纹识别与生产 TTS；开启需先在 TRTC 控制台建应用拿 SdkAppId。
        self.clone_enabled = bool(config.get("clone_enabled")) and bool(
            self.secret_id and self.secret_key and config.get("sdk_app_id")
        )
        self.sdk_app_id = config.get("sdk_app_id")
        self.clone_region = config.get("clone_region", "ap-guangzhou")
        self.clone_model = config.get("clone_model") or "flow_02_turbo"
        self.clone_language = config.get("clone_language", "zh")

        # 注册表（内存镜像 + 文件）；单一 registry 锁，绝不跨 await 持有
        self._registry_lock = threading.Lock()
        self.speakers: List[Dict[str, str]] = []  # [{voiceprint_id, name, created_at}]

        if self.enabled:
            self._load_registry()
            logger.bind(tag=TAG).info(
                f"声纹识别(腾讯云)已启用: group_id={self.group_id}, "
                f"已登记说话人={len(self.speakers)}个, 阈值={self.similarity_threshold}"
            )
        else:
            logger.bind(tag=TAG).warning(
                "声纹识别(腾讯云)未启用：缺少 secret_id/secret_key/group_id 配置"
            )

    # ── 额度耗尽熔断（零额外依赖，仅内存） ──
    @staticmethod
    def _is_quota_error_code(code) -> bool:
        code = str(code or "").strip()
        if not code:
            return False
        return code in _QUOTA_ERROR_CODES or "NoFreeAmount" in code

    @classmethod
    def _is_quota_error_text(cls, text) -> bool:
        text = str(text or "")
        if not text:
            return False
        if "UserHasNoFreeAmount" in text or "NoFreeAmount" in text:
            return True
        return any(code in text for code in _QUOTA_ERROR_CODES)

    def _quota_breaker_remaining(self) -> float:
        with self._quota_breaker_lock:
            return max(0.0, self._quota_breaker_until - time.monotonic())

    def _on_quota_error(self, reason: str) -> bool:
        """记录一次额度耗尽错误；首次/重新熔断返回 True，冷却期内返回 False。"""
        if self.quota_error_cooldown_seconds <= 0:
            return False
        now = time.monotonic()
        with self._quota_breaker_lock:
            if self._quota_breaker_until > now:
                return False
            self._quota_breaker_until = now + self.quota_error_cooldown_seconds
            self._quota_breaker_reason = str(reason or "")
            cooldown = self.quota_error_cooldown_seconds
        logger.bind(tag=TAG).error(
            f"声纹额度耗尽，本地熔断 {cooldown:.0f}s（期间跳过腾讯云声纹 API）: {reason}"
        )
        return True

    def quota_breaker_status(self) -> Dict:
        """给运维/测试看的熔断状态（不改状态）。"""
        remaining = self._quota_breaker_remaining()
        return {
            "enabled": self.quota_error_cooldown_seconds > 0,
            "active": remaining > 0,
            "remaining_seconds": round(remaining, 3),
            "cooldown_seconds": self.quota_error_cooldown_seconds,
            "reason": self._quota_breaker_reason if remaining > 0 else "",
        }

    # ── TC3-HMAC-SHA256 手写签名（与 tencent.py 同源，纯 CPU 不阻塞） ──
    def _sign(self, action: str, request_body: str,
              service: str = _VP_SERVICE, host: str = _VP_HOST,
              version: str = _VP_API_VERSION, region: str = _VP_REGION):
        now = datetime.now(timezone.utc)
        timestamp = str(int(now.timestamp()))
        date = now.strftime("%Y-%m-%d")
        credential_scope = f"{date}/{service}/tc3_request"
        algorithm = "TC3-HMAC-SHA256"
        content_type = "application/json; charset=utf-8"
        canonical_headers = (
            f"content-type:{content_type.lower()}\n"
            f"host:{host.lower()}\n"
            f"x-tc-action:{action.lower()}\n"
        )
        signed_headers = "content-type;host;x-tc-action"
        payload_hash = self._sha256_hex(request_body)
        canonical_request = (
            f"POST\n/\n\n{canonical_headers}\n{signed_headers}\n{payload_hash}"
        )
        hashed_cr = self._sha256_hex(canonical_request)
        string_to_sign = f"{algorithm}\n{timestamp}\n{credential_scope}\n{hashed_cr}"
        secret_date = self._hmac(f"TC3{self.secret_key}", date)
        secret_service = self._hmac(secret_date, service)
        secret_signing = self._hmac(secret_service, "tc3_request")
        signature = self._bytes_to_hex(self._hmac(secret_signing, string_to_sign))
        authorization = (
            f"{algorithm} Credential={self.secret_id}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        )
        return timestamp, authorization

    @staticmethod
    def _sha256_hex(data: str) -> str:
        return VoiceprintProvider._bytes_to_hex(
            hashlib.sha256(data.encode("utf-8")).digest()
        )

    @staticmethod
    def _hmac(key, data: str) -> bytes:
        if isinstance(key, str):
            key = key.encode("utf-8")
        return hmac.new(key, data.encode("utf-8"), hashlib.sha256).digest()

    @staticmethod
    def _bytes_to_hex(b: bytes) -> str:
        return "".join(f"{x:02x}" for x in b)

    # ── aiohttp 调用（无同步 requests 依赖） ──
    async def _call(self, action: str, params: dict, timeout_s: float = 10.0) -> dict:
        """调用腾讯云说话人识别接口，返回 Response 子字典或抛异常。"""
        request_body = json.dumps(params, ensure_ascii=False)
        timestamp, authorization = self._sign(action, request_body)
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "Host": _VP_HOST,
            "Authorization": authorization,
            "X-TC-Action": action,
            "X-TC-Version": _VP_API_VERSION,
            "X-TC-Timestamp": timestamp,
            "X-TC-Region": _VP_REGION,
        }
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    _VP_API_URL,
                    headers=headers,
                    data=request_body,
                    timeout=aiohttp.ClientTimeout(total=timeout_s),
                ) as resp:
                    status = resp.status
                    text = await resp.text()
        except asyncio.TimeoutError:
            raise IOError(f"腾讯云声纹请求超时({timeout_s}s)")
        except aiohttp.ClientError as e:
            raise IOError(f"腾讯云声纹网络异常: {e}")

        if status != 200:
            raise IOError(f"HTTP {status}")
        try:
            j = json.loads(text)
        except ValueError as e:
            raise IOError(f"响应JSON解析失败: {e}")
        resp_obj = j.get("Response", {})
        if "Error" in resp_obj:
            err = resp_obj["Error"]
            code = str(err.get("Code") or "")
            msg = str(err.get("Message") or "")
            if self._is_quota_error_code(code) or self._is_quota_error_text(msg):
                self._on_quota_error(f"{code}: {msg}")
            raise IOError(f"API错误 {code}: {msg}")
        return resp_obj

    # ── 腾讯云「声音复刻」(TRTC VoiceClone)：独立 product/service ──
    async def _call_trtc(self, action: str, params: dict, timeout_s: float = 30.0) -> dict:
        """调用 TRTC 产品族接口（如 VoiceClone）。返回 Response 子字典或抛异常。"""
        request_body = json.dumps(params, ensure_ascii=False)
        timestamp, authorization = self._sign(
            action, request_body,
            service=_TRTCC_SERVICE, host=_TRTCC_HOST,
            version=_TRTCC_API_VERSION, region=self.clone_region,
        )
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "Host": _TRTCC_HOST,
            "Authorization": authorization,
            "X-TC-Action": action,
            "X-TC-Version": _TRTCC_API_VERSION,
            "X-TC-Timestamp": timestamp,
            "X-TC-Region": self.clone_region,
        }
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    _TRTCC_API_URL,
                    headers=headers,
                    data=request_body,
                    timeout=aiohttp.ClientTimeout(total=timeout_s),
                ) as resp:
                    status = resp.status
                    text = await resp.text()
        except asyncio.TimeoutError:
            raise IOError(f"腾讯云声音复刻请求超时({timeout_s}s)")
        except aiohttp.ClientError as e:
            raise IOError(f"腾讯云声音复刻网络异常: {e}")
        if status != 200:
            raise IOError(f"HTTP {status}")
        try:
            j = json.loads(text)
        except ValueError as e:
            raise IOError(f"响应JSON解析失败: {e}")
        resp_obj = j.get("Response", {})
        if "Error" in resp_obj:
            err = resp_obj["Error"]
            raise IOError(f"API错误 {err.get('Code')}: {err.get('Message')}")
        return resp_obj

    @staticmethod
    def _sanitize_clone_name(name: str) -> str:
        """VoiceClone.VoiceName 仅允许数字/字母/下划线，<=36 位。"""
        cleaned = re.sub(r"[^0-9A-Za-z_]", "_", (name or "").strip())
        cleaned = cleaned[:36]
        if not cleaned:
            cleaned = "voice_" + uuid.uuid4().hex[:12]
        return cleaned

    async def clone_voice(self, name: str, wav_data: bytes) -> Optional[str]:
        """一次录音两用：把同一段注册音频复刻为可复用音色，返回 VoiceId。

        best-effort：任何失败（未开启/缺 SdkAppId/时长不符/限频/网络）一律返回 None，
        绝不影响声纹注册主链路。PromptAudio 需 16k 单声道 wav、6–180s；声纹注册
        音频通常 1–8s，不足 6s 时克隆会被服务端拒，属预期（仅告警）。
        """
        if not self.clone_enabled:
            return None
        if not (self.sdk_app_id and self.secret_id and self.secret_key):
            logger.bind(tag=TAG).warning("音色克隆未启用（缺 sdk_app_id 或密钥）")
            return None
        if not wav_data:
            return None
        prompt_b64 = base64.b64encode(wav_data).decode("utf-8")
        params = {
            "SdkAppId": int(self.sdk_app_id),
            "VoiceName": self._sanitize_clone_name(name),
            "PromptAudio": prompt_b64,
            "Model": self.clone_model,
            "Language": self.clone_language,
        }
        try:
            r = await self._call_trtc("VoiceClone", params)
        except Exception as e:
            logger.bind(tag=TAG).warning(f"音色克隆失败(不影响声纹注册): {e}")
            return None
        voice_id = (r.get("Data") or {}).get("VoiceId") or r.get("VoiceId")
        if not voice_id:
            logger.bind(tag=TAG).warning("音色克隆响应缺少 VoiceId(不影响声纹注册)")
            return None
        logger.bind(tag=TAG).info(f"音色克隆成功: {name} -> {voice_id}")
        return voice_id

    def get_cloned_voice_id(self, name: str) -> Optional[str]:
        """按称呼反查已克隆音色 VoiceId（供 FlowTTS 当 VoiceId 使用）。"""
        with self._registry_lock:
            for s in self.speakers:
                if s.get("name") == name:
                    return s.get("voice_id")
        return None

    # ── 注册表持久化 ──
    def _load_registry(self):
        try:
            if not os.path.exists(self.registry_path):
                self.speakers = []
                return
            with open(self.registry_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            # 若 group_id 与当前配置不一致（配置变更），以当前配置为准重建为空
            if data.get("group_id") != self.group_id:
                logger.bind(tag=TAG).warning(
                    f"注册表 group_id({data.get('group_id')}) 与当前配置"
                    f"({self.group_id}) 不一致，已忽略旧注册表"
                )
                self.speakers = []
                return
            self.speakers = data.get("speakers", [])
        except Exception as e:
            logger.bind(tag=TAG).error(f"加载声纹注册表失败: {e}")
            self.speakers = []

    def _save_registry(self):
        os.makedirs(_DATA_DIR, exist_ok=True)
        data = {"group_id": self.group_id, "speakers": self.speakers}
        tmp = self.registry_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, self.registry_path)

    # ── 对外能力 ──
    async def identify_speaker(self, wav_data: bytes, session_id: str) -> Optional[str]:
        """1:N 识别说话人；未启用/无登记/异常时返回 None，低于阈值返回『未知说话人』。"""
        if not self.enabled:
            logger.bind(tag=TAG).debug("声纹识别未启用，跳过识别")
            return None
        remain = self._quota_breaker_remaining()
        if remain > 0:
            logger.bind(tag=TAG).debug(
                f"声纹额度耗尽熔断中(剩余 {remain:.0f}s)，跳过 1:N 识别"
            )
            return None
        # 取内存快照（避免持锁跨 await）
        with self._registry_lock:
            candidates = list(self.speakers)
        if not candidates:
            logger.bind(tag=TAG).debug("无已登记说话人，跳过 1:N 识别")
            return None
        # 单成员组 1:N 无法区分「本人」与「任意陌生人」：唯一候选必被返回，
        # 过阈值即认成该成员（159 "开口叫爸爸"根因）。候选数不足门槛则跳过。
        if len(candidates) < self.min_speakers_for_identify:
            logger.bind(tag=TAG).debug(
                f"已登记说话人 {len(candidates)} 个 < 门槛 "
                f"{self.min_speakers_for_identify}，跳过 1:N 识别（防单成员误认）"
            )
            return None

        b64 = base64.b64encode(wav_data).decode("utf-8")
        params = {
            "VoiceFormat": 1,  # wav
            "SampleRate": 16000,
            "Data": b64,
            "GroupId": self.group_id,
            "TopN": len(candidates),
        }
        t0 = time.monotonic()
        try:
            r = await self._call("VoicePrintGroupVerify", params)
        except Exception as e:
            text = str(e)
            if self._is_quota_error_text(text):
                # 首次/冷却期满会由 _on_quota_error 打 ERROR；冷却期内仅 debug，
                # 不再每轮刷同一条 FailedOperation.UserHasNoFreeAmount。
                self._on_quota_error(text)
            else:
                logger.bind(tag=TAG).error(f"1:N 声纹识别调用失败: {e}")
            return None

        tops = (r.get("Data") or {}).get("VerifyTops") or []
        if not tops:
            logger.bind(tag=TAG).info(f"1:N 无匹配结果(耗时{time.monotonic() - t0:.3f}s)")
            return "未知说话人"

        best = max(tops, key=lambda t: float(t.get("Score", "0")))
        score = float(best.get("Score", "0"))
        if score < self.similarity_threshold:
            logger.bind(tag=TAG).info(
                f"1:N 最高分 {score:.1f} < 阈值 {self.similarity_threshold}，判未知"
                f"(耗时{time.monotonic() - t0:.3f}s)"
            )
            return "未知说话人"

        # 优先用 VoicePrintId 反查 registry 名；缺失则退回 SpeakerId(nick)
        vp_id = best.get("VoicePrintId")
        name = None
        with self._registry_lock:
            for s in self.speakers:
                if s["voiceprint_id"] == vp_id:
                    name = s["name"]
                    break
        if name is None:
            name = best.get("SpeakerId") or "未知说话人"
        logger.bind(tag=TAG).info(
            f"声纹识别成功: {name} (score={score:.1f}, 耗时{time.monotonic() - t0:.3f}s)"
        )
        return name

    async def enroll_speaker(self, name: str, wav_data: bytes) -> Dict:
        """登记一名说话人；成功写入本地注册表并返回 VoicePrintId。"""
        if not self.enabled:
            return {"ok": False, "error": "声纹识别未启用（缺少密钥配置）"}
        name = (name or "").strip()
        if not name or len(name) > 32:
            return {"ok": False, "error": "SpeakerNick 必须 1-32 字符"}
        if not wav_data:
            return {"ok": False, "error": "缺少音频数据"}
        b64 = base64.b64encode(wav_data).decode("utf-8")
        params = {
            "GroupId": self.group_id,
            "SpeakerNick": name,
            "VoiceFormat": 1,
            "SampleRate": 16000,
            "Data": b64,
        }
        try:
            r = await self._call("VoicePrintEnroll", params)
        except Exception as e:
            return {"ok": False, "error": f"注册调用失败: {e}"}
        data = r.get("Data") or r
        vp_id = data.get("VoicePrintId") or r.get("VoicePrintId")
        if not vp_id:
            return {"ok": False, "error": "响应缺少 VoicePrintId"}
        entry = {
            "voiceprint_id": vp_id,
            "name": data.get("SpeakerNick") or name,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        with self._registry_lock:
            # 同名去重：先移除旧登记
            self.speakers = [s for s in self.speakers if s["name"] != name]
            self.speakers.append(entry)
            self._save_registry()
        logger.bind(tag=TAG).info(f"声纹登记成功: {entry['name']} -> {vp_id}")

        # 一次录音两用：best-effort 克隆音色（失败不影响注册）
        voice_id = None
        if self.clone_enabled:
            voice_id = await self.clone_voice(name, wav_data)
            if voice_id:
                with self._registry_lock:
                    for s in self.speakers:
                        if s is entry or s.get("voiceprint_id") == vp_id:
                            s["voice_id"] = voice_id
                    self._save_registry()
                entry["voice_id"] = voice_id

        return {
            "ok": True,
            "voiceprint_id": vp_id,
            "name": entry["name"],
            "voice_id": voice_id,
        }

    def list_speakers(self) -> Dict:
        with self._registry_lock:
            sp = list(self.speakers)
        return {
            "enabled": self.enabled,
            "group_id": self.group_id,
            "speakers": sp,
        }

    async def delete_speaker(self, voiceprint_id: str) -> Dict:
        """删除一名说话人：先清本地登记，再尽力调腾讯侧删除。"""
        if not self.enabled:
            return {"ok": False, "error": "声纹识别未启用"}
        if not voiceprint_id:
            return {"ok": False, "error": "缺少 voiceprint_id"}
        params = {"GroupId": self.group_id, "VoicePrintId": voiceprint_id, "DelMod": 0}
        try:
            await self._call("VoicePrintDelete", params)
        except Exception as e:
            # 即便腾讯侧删除失败，本地仍清理登记，避免死登记占用与误匹配
            logger.bind(tag=TAG).warning(f"腾讯侧删除失败(仍清理本地登记): {e}")
        with self._registry_lock:
            before = len(self.speakers)
            self.speakers = [s for s in self.speakers if s["voiceprint_id"] != voiceprint_id]
            after = len(self.speakers)
            self._save_registry()
        return {
            "ok": True,
            "removed_local": before - after > 0,
            "voiceprint_id": voiceprint_id,
        }


def get_voiceprint_provider(config: dict, user_id: str = "") -> Optional[VoiceprintProvider]:
    """按配置返回（或构造并缓存）腾讯云说话人识别 provider 单例。

    配置缺失 / provider 非 tencent → 返回 None（不影响主链路）。

    多用户隔离（``voiceprint.multi_tenant.enabled``，默认关）：传 user_id 时把
    group_id 派生为 ``<base>_u<sha1(user)[:12]>``，每个用户一个腾讯云 group +
    独立 provider 单例 + 独立注册表文件，云端 1:N 不跨用户。未启用或 user_id 为空
    时退化为历史单 group（兼容存量声纹）。
    """
    vc = (config or {}).get("voiceprint") or {}
    if not vc or vc.get("provider") != "tencent":
        return None
    secret_id = vc.get("secret_id")
    secret_key = vc.get("secret_key")
    base_group = vc.get("group_id")
    if not (secret_id and secret_key and base_group):
        return None
    group_id = base_group
    _mt = vc.get("multi_tenant") or {}
    if isinstance(_mt, dict) and _mt.get("enabled") and user_id:
        group_id = derive_group_id(base_group, user_id)
    key = (secret_id, secret_key, group_id)
    with _provider_cache_lock:
        if key in _provider_cache:
            return _provider_cache[key]
        eff = dict(vc)
        eff["group_id"] = group_id
        eff["base_group"] = base_group
        p = VoiceprintProvider(eff)
        _provider_cache[key] = p
        return p
