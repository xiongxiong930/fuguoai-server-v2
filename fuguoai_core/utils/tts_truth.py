"""TTS 生效配置解析（读运行时配置真值，不读 config.yaml 模板）。

背景（2026-12-10 音色映射 bug）：
- 生产真值在 ``data/.config.yaml``，由 app 启动注入 config_holder；
- ``agent_config_routes._global_config()`` 直读根 config.yaml 模板，返回
  ``selected_module.TTS=TencentTTS`` / ``voice=402001``，与真实运行的
  ``router→aliyun→AliyunTTS.longanqin_v3`` 完全不符 → 小程序音色显示错、
  PUT 写 AliyunTTS 又因模板无该键被 422 拒。

本模块提供统一解析：
- ``runtime_config()``       → 服务进程内已加载的合并真值（config_holder）
- ``effective_provider()``   → 解析 router.default 别名 → 真实 provider key
- ``provider_voices()``      → 该 provider 的可用音色（真值优先，白名单兜底）
- ``supported_providers()``  → 真值 + 模板并集的 provider key（供 PUT 校验）

只读、零 token、零副作用；任何异常回落到模板/静态表，绝不中断请求。
"""

import logging

logger = logging.getLogger("tts_truth")

# 后端别名（router.default / type）→ TTS 配置段的 provider key
_BACKEND_TO_KEY = {
    "aliyun": "AliyunTTS",
    "tencent": "TencentTTS",
    "edge": "EdgeTTS",
    "flowtts": "FlowTTS",
    "cosyvoice": "CosyVoice",
}

# 已知可用音色：阿里云唯一真源在 aliyun_voices（2026-12-10 实测 25 个，含 6 个方言）；
# 腾讯/Edge 从小程序 validators.js 搬运。仅在配置段未声明可选列表时作兜底。
try:
    from fuguoai_core.utils.aliyun_voices import VOICES as _ALIYUN_VOICE_TABLE
except Exception:  # noqa: BLE001
    _ALIYUN_VOICE_TABLE = {}
_KNOWN_VOICES = {
    "AliyunTTS": dict(_ALIYUN_VOICE_TABLE),
    "TencentTTS": {
        "402001": "云小团（女·温柔甜美）★推荐",
        "402000": "云晓芙（女·聊天）",
        "402002": "云大围（男·磁性）",
        "403013": "云小璇（女·活力青年）",
        "403014": "云佳洁（女·轻熟姐姐）",
        "403010": "云嘉和（男·温和）",
        "403011": "云嘉瑜（女·情感解说）",
        "403012": "云嘉辉（男·激情解说）",
        "403009": "云嘉尔（男·慵懒）",
        "403005": "云雅琴（女·沉稳老师）",
        "403000": "云小朵（女·特色女童声）",
        "403003": "云小天（男·青春校园）",
        "403004": "云大川（男·活力老师）",
        "403008": "云小洋（男童·机灵）",
        "403006": "YunMia（女·美音助手）",
        "403007": "YunLeo（男·美音助手）",
        "602003": "爱小悠（女·情感丰富）",
        "502001": "智小柔（女·聊天）",
        "502003": "智小敏（女·聊天）",
        "502006": "智小悟（男·阳光）",
        "603004": "温柔小柠（女）",
        "603006": "沉稳青叔（男）",
        "603007": "邻家女孩（女）",
        "602004": "暖心阿灿（男）",
        "602005": "专业梓欣（女）",
        "1001": "智瑜（女·情感）",
        "1002": "智聆（女）",
        "1004": "智云（男）",
        "1005": "智莉（女）",
        "1009": "智芸（女）",
        "1010": "智华（男）",
        "1013": "智辉（男）",
        "1051": "WeRose（女·英文）",
    },
    "EdgeTTS": {
        # 只留实测能稳定出音频的标准音色。方言音色 liaoning-Xiaobai /
        # shaanxi-Xiaobei / sichuan-Yunxi 微软服务侧收到 turn.start 后不发音频
        # 直接关连接(close 1007)，句句走 15s 超时兜底 → 真机卡顿（12-14 实证），
        # 一律不暴露。liaoning-Xiaobei 虽可用但按用户口径一并不要。
        "zh-CN-XiaoxiaoNeural": "晓晓（女·青年）",
        "zh-CN-YunxiNeural": "云希（男·青年）",
        "zh-CN-YunyangNeural": "云扬（男·新闻）",
        "zh-CN-XiaoyiNeural": "小艺（女）",
    },
}

# 小程序可选服务商白名单：只暴露确实能出声的三家，避免列出配置模板里
# 一堆没配密钥的厂商（选了能过校验但初始化失败 → 静音）。
# CosyVoice 是本机方言后端、FlowTTS 需克隆 VoiceId，均不对小程序暴露。
_PROVIDER_LABELS = {
    "AliyunTTS": "阿里云百炼（CosyVoice）",
    "TencentTTS": "腾讯云语音合成",
    "EdgeTTS": "微软 Edge TTS",
}
_SELECTABLE_PROVIDERS = ("AliyunTTS", "TencentTTS", "EdgeTTS")


def runtime_config() -> dict:
    """服务进程内已加载的合并配置真值；取不到返回 {}。"""
    try:
        from fuguoai_core.utils.config_holder import get_config

        return get_config() or {}
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[tts_truth] runtime_config unavailable: {e}")
        return {}


def _provider_key(raw) -> str:
    """把 router 别名 / provider key / 大小写差异统一成 TTS 配置段 key。"""
    if not raw:
        return ""
    s = str(raw).strip()
    if s in _BACKEND_TO_KEY:
        return _BACKEND_TO_KEY[s]
    # 已是 provider key（如 AliyunTTS）原样返回
    return s


def effective_provider(config: dict = None, device_override_provider: str = "") -> str:
    """返回当前实际生效的 TTS provider key。

    优先级：设备级 overlay.tts_provider > selected_module.TTS > 兜底。
    selected_module.TTS == 'router' 时解析 router.default 别名。
    """
    cfg = config if isinstance(config, dict) else runtime_config()
    if device_override_provider:
        return _provider_key(device_override_provider)

    try:
        sel = (cfg.get("selected_module") or {}).get("TTS")
    except Exception:  # noqa: BLE001
        sel = None

    if sel and str(sel).lower() != "router":
        return _provider_key(sel)

    # router：解析 default 别名
    try:
        router = ((cfg.get("TTS") or {}).get("router") or {})
        default = router.get("default")
    except Exception:  # noqa: BLE001
        default = None
    if default:
        return _provider_key(default)
    return _provider_key(sel)


def effective_voice(config: dict = None, provider: str = "", device_override_voice=""):
    """返回该 provider 当前生效音色；设备级覆盖优先。"""
    if device_override_voice:
        return device_override_voice
    cfg = config if isinstance(config, dict) else runtime_config()
    p = provider or effective_provider(cfg)
    try:
        v = ((cfg.get("TTS") or {}).get(p) or {}).get("voice")
        return v
    except Exception:  # noqa: BLE001
        return None


def provider_voices(provider: str, config: dict = None):
    """返回 [(id, label), ...]。优先配置段显式 voices，其次已知白名单，最后当前 voice。"""
    cfg = config if isinstance(config, dict) else runtime_config()
    section = {}
    try:
        section = ((cfg.get("TTS") or {}).get(provider) or {})
    except Exception:  # noqa: BLE001
        pass

    # 1) 配置段显式可选列表（兼容 [{id,label}] 或 {id:label} 或纯 id 列表）
    raw = section.get("voices")
    if isinstance(raw, list) and raw:
        out = []
        for item in raw:
            if isinstance(item, dict) and item.get("id"):
                out.append((str(item["id"]), str(item.get("label") or item["id"])))
            elif isinstance(item, str):
                out.append((item, item))
        if out:
            return out
    if isinstance(raw, dict) and raw:
        return [(str(k), str(v)) for k, v in raw.items()]

    # 2) 已知白名单
    known = _KNOWN_VOICES.get(provider)
    if known:
        return [(k, v) for k, v in known.items()]

    # 3) 仅当前 voice 一个
    voice = section.get("voice")
    if voice not in (None, ""):
        return [(str(voice), str(voice))]
    return []


def supported_providers(config: dict = None, template_config: dict = None):
    """返回可写入的 provider key 列表：真值 TTS 段 ∪ 模板 TTS 段（去掉 router 等非 provider 键）。"""
    skip = {"router"}
    keys = []
    for cfg in (config if isinstance(config, dict) else runtime_config(),
                template_config or {}):
        try:
            for k in (cfg.get("TTS") or {}).keys():
                if k not in skip and k not in keys:
                    keys.append(k)
        except Exception:  # noqa: BLE001
            continue
    return keys


def selectable_providers(config: dict = None):
    """小程序服务商下拉真值：仅返回运行时配置里**确实存在**的可出声服务商。

    返回 [{"id","name","default_voice","voices"}], 顺序固定 阿里/腾讯/Edge。
    - 配置段不存在 → 不列出（避免列出没配密钥的厂商）
    - voices 由 provider_voices 解析（真值 → 白名单 → 当前 voice）
    - default_voice 取配置段 voice，不在 voices 里则回落首个
    """
    cfg = config if isinstance(config, dict) else runtime_config()
    tts = {}
    try:
        tts = cfg.get("TTS") or {}
    except Exception:  # noqa: BLE001
        pass

    out = []
    for key in _SELECTABLE_PROVIDERS:
        section = tts.get(key)
        if not isinstance(section, dict):
            continue
        # EdgeTTS 默认不列入小程序下拉（保守默认，非服务不可用）：
        # 2026-12-14 定案——此前 403 真因是 edge_tts 7.2.6 只发 Sec-MS-GEC v1
        # token，微软升级鉴权到 v2 后拒绝；不是机房 IP 被封（同机同网 7.4.2
        # 成功、7.2.6 失败，已分离变量实证）。requirements 已升 7.4.2 走 v2，
        # 合成可用。如需在下拉开放微软音色，配置段显式 edge_selector_enabled: true。
        if key == "EdgeTTS" and not section.get("edge_selector_enabled"):
            continue
        voices = provider_voices(key, cfg)  # [(id,label)]
        voice_ids = [v[0] for v in voices]
        default = section.get("voice")
        default = str(default) if default not in (None, "") else ""
        if default not in voice_ids:
            default = voice_ids[0] if voice_ids else ""
        out.append({
            "id": key,
            "name": _PROVIDER_LABELS.get(key, key),
            "default_voice": default,
            "voices": [{"id": k, "label": v} for k, v in voices],
        })
    return out
