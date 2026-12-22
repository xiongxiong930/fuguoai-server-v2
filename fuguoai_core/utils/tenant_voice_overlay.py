"""租户级默认音色（连接建立时应用）。

背景：设备音色有两级来源——设备级覆盖（device_agent_config.voice，最高）
与全局默认（data/.config.yaml 的 TTS.<provider>.voice）。此前没有租户级，
导致同一后端多租户时，甲方租户（如和平里）的新设备只能跟着全局默认走，
要改就得动全局、误伤主小程序和其他租户。

本模块在 ``apply_device_overlay`` 之后调用，补上中间一级：

    设备级覆盖 > 租户级默认（TenantRuntime.tenants.<tid>.default_voice） > 全局默认

设计要点（与既有覆盖层一致，零风险）：
- 仅连接建立时 merge 一次，不打断对话、不热切、不重建 TTS 实例。
- 设备已有音色覆盖时原样返回（覆盖优先，绝不改写甲方/用户主动选的音色）。
- 只处理非 default 租户；default 租户、主小程序、无映射设备零影响。
- 只接受属于当前 provider 合法音色列表的 ID，防止把腾讯 ID 塞进阿里云配置串味。
- 任何异常都静默返回 config，绝不中断连接（fail-open 到既有行为）。
"""

import logging

TAG = "tenant_voice_overlay"
logger = logging.getLogger(TAG)

_DEFAULT_TENANT = "default"


def _tenant_default_voice(tenant_id: str) -> str:
    """从合并后的生产配置读租户默认音色；没有配置返回空串。"""
    if not tenant_id or tenant_id == _DEFAULT_TENANT:
        return ""
    try:
        from fuguoai_core.utils.config_holder import get_config

        cfg = get_config() or {}
        rt = cfg.get("TenantRuntime") or {}
        tenants = rt.get("tenants") or {}
        raw = tenants.get(tenant_id) or {}
        if not isinstance(raw, dict):
            return ""
        return str(raw.get("default_voice") or "").strip()
    except Exception:
        return ""


def _device_has_voice_override(device_id: str) -> bool:
    """设备是否已有显式音色覆盖（有则租户默认不得改写）。"""
    if not device_id:
        return False
    try:
        from fuguoai_core.utils.agent_config_store import get_agent_config_store

        row = get_agent_config_store().get_config(device_id)
        return bool(row and row.get("voice"))
    except Exception:
        # 存储不可用按"无覆盖"处理，仍可应用租户默认；不中断连接。
        return False


def _voice_allowed(provider: str, voice: str) -> bool:
    """音色 ID 是否属于当前 provider 的合法列表，防止跨服务商串味。"""
    if not provider or not voice:
        return False
    try:
        from fuguoai_core.utils import tts_truth

        ids = {str(v[0]) for v in tts_truth.provider_voices(provider)}
        return voice in ids
    except Exception:
        return False


def apply_tenant_voice_default(config: dict, device_id: str) -> str:
    """把租户默认音色 merge 进 config（原地修改）。

    Returns:
        实际写入的音色 ID；未写入返回空串（便于日志/测试核查）。
    """
    if not isinstance(config, dict) or not device_id:
        return ""

    try:
        from fuguoai_core.utils.brand_kb import resolve_tenant_id

        tid = resolve_tenant_id(config, device_id)
    except Exception:
        return ""
    if not tid or tid == _DEFAULT_TENANT:
        return ""

    default_voice = _tenant_default_voice(tid)
    if not default_voice:
        return ""

    # 设备已有主动选择的音色 → 覆盖优先，绝不改写。
    if _device_has_voice_override(device_id):
        return ""

    provider = (config.get("selected_module") or {}).get("TTS") or ""
    if not _voice_allowed(provider, default_voice):
        logger.warning(
            f"租户默认音色跳过(非法音色或provider不匹配): tid={tid} "
            f"provider={provider} voice={default_voice}"
        )
        return ""

    try:
        tts_cfg = config.setdefault("TTS", {}).setdefault(provider, {})
        tts_cfg["voice"] = default_voice
        logger.info(
            f"已应用租户默认音色: device={device_id} tid={tid} "
            f"provider={provider} voice={default_voice}"
        )
        return default_voice
    except Exception as e:
        logger.warning(f"应用租户默认音色失败(已忽略): device={device_id} err={e}")
        return ""
