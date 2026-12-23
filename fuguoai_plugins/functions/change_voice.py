"""语音切音色工具（复果自有实现）。

LLM 通过 ``change_voice`` 把设备 TTS 音色切换成用户口头指定的音色或方言，
例如「换成四川话」「用东北话」「换个女声」「用琴琴」。

实现要点（永久生效，与小程序共用同一份设备配置）：
1. 中文说法 → voice id 映射，唯一真源在 utils/aliyun_voices.py 的白名单：
   - 方言名（四川话/东北话/广东话/陕西话/山东话/湖南话/河南话/安徽话）
     → `longanhuan_v3@方言`（合成时由 provider 解析出 input.instruction）
   - 音色名（琴琴/欢欢/老铁/虎虎…）→ 对应 voice id
   - 也接受直接传 voice id（大小写归一）
2. 原地改 conn.tts.voice：base 的 TTS 工作线程下一轮合成即生效；
   方言的 instruction 在合成时从 voice 解析，故热切自动生效，不重建实例。
3. 持久化到 agent_config_store（device_binding 同一份 device_id），
   重连后 overlay 会重新注入；小程序设备配置页也同步显示。

安全边界：只放行白名单音色；未支持方言（如武汉话）明确拒绝并回话，
绝不写入会导致 HTTP400 静音的 voice id。

对外契约：工具名 change_voice、参数 schema、Action.RESPONSE 稳定。
"""

from __future__ import annotations

import re

from typing import TYPE_CHECKING, Dict, Optional, Tuple

from fuguoai_config.logger import setup_logging
from fuguoai_plugins.register import (
    Action,
    ActionResponse,
    ToolType,
    register_function,
)

if TYPE_CHECKING:
    from fuguoai_core.connection import ConnectionHandler

TAG = __name__
logger = setup_logging()

# 方言中文说法 → 白名单里的 voice id。
# 只列实测可用的 8 种；武汉话等不支持方言不列，命中时明确拒绝。
_DIALECT_TO_VOICE: Dict[str, str] = {
    "四川话": "longanhuan_v3@四川话",
    "东北话": "longanhuan_v3@东北话",
    "广东话": "longanhuan_v3@广东话",
    "粤语": "longanhuan_v3@广东话",
    "陕西话": "longanhuan_v3@陕西话",
    "山东话": "longanhuan_v3@山东话",
    "湖南话": "longanhuan_v3@湖南话",
    "河南话": "longanhuan_v3@河南话",
    "安徽话": "longanhuan_v3@安徽话",
}

# 音色中文别名 → voice id。从 aliyun_voices 白名单的 label 首段自动生成，
# 这里再补几个口语常见说法。
_EXTRA_ALIASES: Dict[str, str] = {
    "琴琴": "longanqin_v3",
    "欢欢": "longanhuan_v3",
    "老姨": "longlaoyi_v3",
    "文文": "longanwen_v3",
    "洋洋": "longanyang",
    "虎虎": "longhuhu_v3",
    "老铁": "longlaotie_v3",
    "陕哥": "longshange_v3",
    "普通话": "longanqin_v3",
}

# 明确不支持、容易被用户点名的方言 → 给用户一个解释性话术，而非静默失败
_UNSUPPORTED_DIALECTS = ("武汉话", "湖北话", "天津话", "上海话", "南京话", "北京话")

# 腾讯音色口语别名：腾讯 VoiceType 必须是数字，且交付版租户限定腾讯。
# 这里只做「明确能对应」的映射，不猜方言，避免口头切到错误音色。
_TENCENT_EXTRA_ALIASES: Dict[str, str] = {
    "云小团": "402001",
    "云晓芙": "402000",
    "云大围": "402002",
    "云小璇": "403013",
    "云雅琴": "403005",
    "云小洋": "403008",
    "男生": "402002",
    "男声": "402002",
    "女生": "402001",
    "女声": "402001",
    "推荐": "402001",
    # 口语「小女孩儿/小姑娘」不要靠 LLM 猜，直接映射腾讯女童声。
    "小女孩": "403000",
    "小女孩儿": "403000",
    "小姑娘": "403000",
    "女童": "403000",
    "男童": "403008",
    "小男孩": "403008",
    "小男孩儿": "403008",
}

# 口头切服务商：用户说「阿里云 / 腾讯」时切 TTS provider，而不是把厂商名当音色名。
# 只列用户最可能的说法；provider 是否真的可用由 resolve_provider() 再查运行时真值。
_PROVIDER_ALIASES: Dict[str, str] = {
    "阿里云": "AliyunTTS",
    "阿里": "AliyunTTS",
    "aliyun": "AliyunTTS",
    "aliyuntss": "AliyunTTS",
    "腾讯云": "TencentTTS",
    "腾讯": "TencentTTS",
    "tencent": "TencentTTS",
    "tencenttss": "TencentTTS",
}


def _build_voice_catalog(provider: str = "AliyunTTS") -> Tuple[Dict[str, str], Dict[str, str]]:
    """(低名 voice id → 展示名, 中文别名 → voice id)，按 provider 从真源构建。"""
    if provider == "TencentTTS":
        try:
            from fuguoai_core.utils.tts_truth import provider_voices

            pairs = provider_voices("TencentTTS")
        except Exception:  # noqa: BLE001
            return {}, {}
        by_id: Dict[str, str] = {}
        alias: Dict[str, str] = {}
        for vid, label in pairs:
            vid = str(vid).strip()
            by_id[vid.lower()] = label
            # label 形如「云小团（女·温柔甜美）★推荐」→ 取括号前首段作别名
            short = re.split(r"[（(]", label, maxsplit=1)[0].strip()
            if short and short not in alias:
                alias[short] = vid
        alias.update(_TENCENT_EXTRA_ALIASES)
        return by_id, alias

    try:
        from fuguoai_core.utils.aliyun_voices import VOICES
    except Exception:  # noqa: BLE001
        return {}, {}
    by_id: Dict[str, str] = {}
    alias: Dict[str, str] = {}
    for vid, label in VOICES.items():
        base = vid.split("@", 1)[0]
        by_id[base.lower()] = label
        # label 形如「琴琴·温柔女声」/「欢欢·四川话」→ 取「·」前首段作别名
        short = label.split("·", 1)[0].strip()
        if short and short not in alias:
            alias[short] = vid
    alias.update(_EXTRA_ALIASES)
    alias.update(_DIALECT_TO_VOICE)
    return by_id, alias


def resolve_voice(text: str, provider: str = "AliyunTTS") -> Tuple[str, str]:
    """把中文说法解析为 (voice_id, 展示名)；无法解析返回 ("", 原因)。

    provider=TencentTTS 时只返回数字音色（且为 int），防止字符串别名污染 VoiceType。
    """
    raw = (text or "").strip()
    if not raw:
        return "", "没有听清想换成什么声音"

    # 去掉常见口语前缀
    normalized = raw
    for prefix in ("换成", "切换成", "改成", "用", "换成用", "设置成", "换到", "说"):
        if normalized.startswith(prefix) and len(normalized) > len(prefix):
            normalized = normalized[len(prefix):].strip()
            break
    # 尾部的「说话/声音/音色/吧/哈」等语气词
    for suffix in ("说话", "声音", "音色", "吧", "哈", "呀", "呢", "啊", "的话"):
        if normalized.endswith(suffix) and len(normalized) > len(suffix):
            normalized = normalized[:-len(suffix)].strip()
            break

    by_id, alias = _build_voice_catalog(provider)
    # voice id → 展示名（label 首段），用于回话
    id_to_label: Dict[str, str] = {}
    for vid, label in by_id.items():
        id_to_label[vid] = re.split(r"[（(·]", label, maxsplit=1)[0].strip() or label
    # 别名仅作兜底（catalog 没覆盖到的），避免「普通话」覆盖「琴琴」
    extra_aliases = _TENCENT_EXTRA_ALIASES if provider == "TencentTTS" else _EXTRA_ALIASES
    for alias_name, vid in extra_aliases.items():
        id_to_label.setdefault(vid, alias_name)
    if provider != "TencentTTS":
        for dialect, vid in _DIALECT_TO_VOICE.items():
            id_to_label.setdefault(vid, dialect)

    def _out(vid):
        # 腾讯 VoiceType 必须是 int；把 "402001" 字符串在这里就归一化。
        if provider == "TencentTTS":
            s = str(vid).strip()
            if s.isdigit():
                return int(s)
        return vid

    # 1) 直接传 voice id（含 @方言）
    if normalized in by_id or normalized.split("@", 1)[0] in by_id:
        vid = normalized
        base = vid.split("@", 1)[0]
        if "@" in vid:
            label = alias.get(vid, "%s·%s" % (id_to_label.get(base, base), vid.split("@", 1)[1]))
        else:
            label = id_to_label.get(vid, by_id.get(base, base))
        return _out(vid), label

    # 2) 中文别名 / 方言：用户说的名字本身就是最好的展示名
    if normalized in alias:
        vid = alias[normalized]
        return _out(vid), id_to_label.get(vid, normalized)

    # 3) 腾讯设备：明确告知不支持方言切换，并给出本 provider 的真实候选。
    if provider == "TencentTTS":
        hint = (
            "可以说云小团、云大围、云大川、云小天、云嘉和、云小璇、云雅琴、"
            "云小朵、云小洋、云晓芙、男生、女生"
        )
        tencent_dialects = _DIALECT_TO_VOICE.keys() | {"北京话", "天津话", "武汉话", "上海话"}
        for d in tencent_dialects:
            if d in normalized:
                return "", "当前设备使用腾讯云音色，不支持「%s」方言切换；%s" % (d, hint)
        return "", "没有找到「%s」这个音色，%s" % (raw, hint)

    # 4) 阿里云设备：不支持的方言解释性拒绝，不静音
    for d in _UNSUPPORTED_DIALECTS:
        if d in normalized:
            return "", "暂时没有%s，我可以换成四川话、东北话或广东话" % d

    return "", "没有找到「%s」这个音色，可以说方言名或音色名" % raw


def resolve_provider(text: str) -> Tuple[str, str]:
    """把「阿里云/腾讯」解析为 (provider_key, 展示名)。

    只返回运行时确实启用的服务商，避免口头切到一个没配密钥的 provider 导致静音。
    复用 resolve_voice 的口语前缀/语气词归一规则，所以「换成阿里云」「用腾讯云吧」
    都能识别。
    """
    raw = (text or "").strip()
    if not raw:
        return "", ""
    normalized = raw
    for prefix in ("换成", "切换成", "改成", "用", "换成用", "设置成", "换到", "说"):
        if normalized.startswith(prefix) and len(normalized) > len(prefix):
            normalized = normalized[len(prefix):].strip()
            break
    for suffix in ("说话", "声音", "音色", "吧", "哈", "呀", "呢", "啊", "的话"):
        if normalized.endswith(suffix) and len(normalized) > len(suffix):
            normalized = normalized[:-len(suffix)].strip()
            break
    key = _PROVIDER_ALIASES.get(normalized) or _PROVIDER_ALIASES.get(normalized.lower())
    if not key:
        return "", ""
    try:
        from fuguoai_core.utils.tts_truth import selectable_providers

        for item in selectable_providers():
            if item.get("id") == key:
                return key, str(item.get("name") or key)
    except Exception:  # noqa: BLE001
        pass
    return "", ""


def _default_voice_for_provider(provider: str) -> Tuple[str, str]:
    """取该服务商在运行时真值里的默认音色 (voice_id, label)。"""
    try:
        from fuguoai_core.utils.tts_truth import selectable_providers

        for item in selectable_providers():
            if item.get("id") != provider:
                continue
            voice_id = str(item.get("default_voice") or "").strip()
            label = ""
            for v in item.get("voices") or []:
                if str(v.get("id")) == voice_id:
                    label = str(v.get("label") or "")
                    break
            return voice_id, label
    except Exception:  # noqa: BLE001
        pass
    return "", ""


# 明确的口头切音色祈使句前缀。只认带命令动词的说法，裸音色名（如「四川话」）
# 不短路——那更可能是回答别人的问题，交给 LLM 判断。
_VOICE_CMD_PREFIXES = (
    "换成用", "切换成用", "切换到", "切换成", "切换为", "换成", "换用", "改成",
    "改为", "换到", "变声成", "变声为", "设置成", "设置为", "来个", "来点",
    "换一个", "换个", "用", "说", "换",
)
# 询问能力/条件句不短路：这些要说方言不等于现在就换。
_VOICE_CMD_EXCLUDE = ("吗", "什么", "哪些", "能不能", "可不可以", "会不会", "怎么", "?")


def detect_voice_change_command(query: str, provider: str = "AliyunTTS") -> Optional[str]:
    """识别明确的口头切音色命令，命中返回交给 change_voice 的 voice_name。

    只短路「换成X / 用X / 换X」这类带动词的祈使句，且 X 必须能在白名单里
    解析出 voice id；未支持方言（武汉话等）也短路，让工具出解释性拒绝。
    其余一律返回 None，继续走 LLM，零行为变更。
    """
    s = str(query or "").strip().rstrip("。.！!？?~～，,;；").strip()
    if not s or len(s) > 16:
        return None
    if any(k in s for k in _VOICE_CMD_EXCLUDE):
        return None
    candidate = None
    for prefix in _VOICE_CMD_PREFIXES:
        if s.startswith(prefix):
            candidate = s[len(prefix):].strip()
            break
    if not candidate:
        return None
    # 「换成阿里云/腾讯」是切服务商，必须同样短路，不能依赖 LLM 是否愿意调工具。
    if resolve_provider(candidate)[0]:
        return candidate
    # 音色别名是 provider 相关的（云小璇/男生/小女孩儿只在腾讯有效）。
    # 必须按设备当前 provider 解析，否则这些祈使句漏过短路，交给 LLM 后
    # 就会出现“嘴上说已换、实际没调工具”的假切换。
    voice_id, _ = resolve_voice(candidate, provider)
    if voice_id:
        return candidate
    if any(d in candidate for d in _UNSUPPORTED_DIALECTS):
        return candidate
    return None


change_voice_function_desc = {
    "type": "function",
    "function": {
        "name": "change_voice",
        "description": (
            "当用户要求更换说话声音、音色、方言或语音服务商时调用，例如「换成四川话」"
            "「用东北话」「换个女声」「用琴琴」「换成阿里云」「换成腾讯」。"
            "说具体音色/方言时只在设备当前服务商内选；说阿里云/腾讯才是切服务商。"
            "音色或服务商是否可用由工具按运行时配置校验，不要凭记忆列举方言或未确认音色，"
            "按工具返回的话术回答。切换后永久生效；服务商切换下一段生效，不掉线。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "voice_name": {
                    "type": "string",
                    "description": "用户说的音色或方言名称，如「四川话」「琴琴」「东北话」",
                },
            },
            "required": ["voice_name"],
        },
    },
}


def _current_provider(conn: "ConnectionHandler", device_id: str) -> str:
    """取设备当前生效的 TTS provider：口头切音色只在当前 provider 内选音色。

    绝不因为一句「换成虎虎」就把腾讯租户静默切到阿里云；交付版只允许腾讯。
    """
    cfg = getattr(conn, "config", {}) or {}
    sel = ""
    if isinstance(cfg, dict):
        sel = ((cfg.get("selected_module") or {}).get("TTS") or "")
    if sel and str(sel).lower() != "router":
        return str(sel)
    try:
        from fuguoai_core.utils.agent_config_store import get_agent_config_store

        row = get_agent_config_store().get_config(device_id)
        if row and row.get("tts_provider"):
            return str(row["tts_provider"])
    except Exception:  # noqa: BLE001
        pass
    return "AliyunTTS"


@register_function("change_voice", change_voice_function_desc, ToolType.SYSTEM_CTL)
def change_voice(conn: "ConnectionHandler", voice_name: str = ""):
    """按 LLM 指令切换设备音色/服务商：原地更新 + 持久化。"""
    device_id = getattr(conn, "device_id", "") or ""
    provider = _current_provider(conn, device_id)

    # 0) 服务商切换：「换成阿里云/腾讯」不是音色名，走与小程序同一条热切链路。
    #    写库 → conn.request_config_reload() → 在线时原地重建 TTS 实例（下一段生效），
    #    绝不主动断连、不重启设备。
    target_provider, provider_label = resolve_provider(voice_name)
    if target_provider:
        if target_provider == provider:
            return ActionResponse(
                action=Action.RESPONSE,
                result="音色未变化",
                response="当前已经使用%s音色了" % provider_label,
            )
        voice_id, voice_label = _default_voice_for_provider(target_provider)
        if not voice_id:
            return ActionResponse(
                action=Action.RESPONSE,
                result="服务商切换失败",
                response="当前后端没有启用%s音色" % provider_label,
            )
        persisted = False
        try:
            from fuguoai_core.utils.agent_config_store import get_agent_config_store

            row = get_agent_config_store().put_config(
                device_id,
                {"tts_provider": target_provider, "voice": voice_id},
            )
            persisted = bool(row)
        except Exception as e:  # noqa: BLE001
            logger.bind(tag=TAG).warning(
                f"服务商持久化失败 device={device_id}: {e}"
            )
        if not persisted:
            return ActionResponse(
                action=Action.RESPONSE,
                result="服务商切换失败",
                response="保存%s配置失败，请稍后再试" % provider_label,
            )
        hot = {}
        try:
            hot = conn.request_config_reload() or {}
        except Exception as e:  # noqa: BLE001
            logger.bind(tag=TAG).warning(f"服务商热切失败 device={device_id}: {e}")
        logger.bind(tag=TAG).info(
            f"服务商切换: device={device_id} {provider}→{target_provider} "
            f"voice={voice_id} hot={hot.get('hot_reload')} reason={hot.get('reason', '')}"
        )
        if hot.get("hot_reload"):
            response = "好的，我换成%s的%s了，下一段生效" % (
                provider_label, voice_label or "音色"
            )
        elif hot.get("reconnect_required"):
            response = "已切换到%s，下次连接生效" % provider_label
        else:
            response = "已保存为%s，下一段生效" % provider_label
        return ActionResponse(
            action=Action.RESPONSE,
            result="服务商已切换",
            response=response,
        )

    voice_id, label = resolve_voice(voice_name, provider)
    if not voice_id:
        logger.bind(tag=TAG).info(f"音色切换被拒: input={voice_name!r} reason={label}")
        return ActionResponse(
            action=Action.RESPONSE, result="音色切换失败", response=label
        )

    # 1) 原地更新真正发声的 TTS 实例。
    #    生产是 router 模式：conn.tts 是路由器，本身没有 voice 属性，
    #    真正合成的是它的子后端（router.backends["aliyun"]）。
    #    必须改到每个 carry voice 的实例（含 router 的各子后端 + 兜底），
    #    否则会误报"已切换"但声音不变。
    changed = False
    tts_inst = getattr(conn, "tts", None)

    def _apply(obj, numeric_only=False):
        nonlocal changed
        if obj is None or not hasattr(obj, "voice"):
            return
        old = getattr(obj, "voice")
        target = voice_id
        if numeric_only:
            # 腾讯兜底 VoiceType 必须是 int64。阿里云字符串音色
            # (longanhuan_v3@四川话)写进去后，一旦主用返回空音频转兜底，
            # 腾讯云报 InvalidParameter(VoiceType 应为 int64) → 整句静音。
            # 非数字音色一律不写兜底，保留其原有合法数字音色。
            s = str(voice_id).strip()
            if not (s.isdigit() or (s.startswith("-") and s[1:].isdigit())):
                return
            target = int(s)
        if isinstance(target, int):
            # 数字音色：必须是真 int（旧值可能是 "1005" 字符串，需纠正类型）
            if old != target:
                obj.voice = target
                changed = True
                # 腾讯 VoiceType 写在 WSS 预建连接 URL 里，换音色必须作废旧槽，
                # 否则下一句仍走老连接 → 日志显示已切但听感不变。
                if hasattr(obj, "_prebuilt"):
                    obj._prebuilt = None
                logger.bind(tag=TAG).info(
                    f"音色热切: device={device_id} {type(obj).__name__} {old}→{target}"
                )
        elif str(old) != str(target):
            obj.voice = target
            changed = True
            logger.bind(tag=TAG).info(
                f"音色热切: device={device_id} {type(obj).__name__} {old}→{target}"
            )

    if tts_inst is not None:
        _apply(tts_inst)
        # router：子后端各自持有 voice，逐一同步；兜底只收数字音色，
        # 避免主用(string 音色)偶发空音频转兜底时整句静音。
        backends = getattr(tts_inst, "backends", None)
        if isinstance(backends, dict):
            for name, b in backends.items():
                _apply(b, numeric_only=(name != "aliyun"))
        _apply(getattr(tts_inst, "_fallback_tts", None), numeric_only=True)
        for attr in ("aliyun", "tencent", "cosyvoice"):
            _apply(getattr(tts_inst, attr, None), numeric_only=(attr != "aliyun"))

    # 2) 持久化到设备配置：重连 overlay 重新注入，小程序同步显示。
    #    即使本次会话没有在线 TTS 实例（懒初始化未触发），配置也必须落库，
    #    下一轮建连时由 overlay 生效。
    persisted = False
    if device_id:
        try:
            from fuguoai_core.utils.agent_config_store import get_agent_config_store

            row = get_agent_config_store().put_config(
                device_id,
                {"tts_provider": provider, "voice": voice_id},
            )
            persisted = bool(row)
        except Exception as e:  # noqa: BLE001
            logger.bind(tag=TAG).warning(
                f"音色持久化失败（本次会话仍已切换）device={device_id}: {e}"
            )

    if not changed and not persisted:
        return ActionResponse(
            action=Action.RESPONSE,
            result="音色未变化",
            response="现在已经是%s了" % label,
        )

    return ActionResponse(
        action=Action.RESPONSE,
        result="音色已切换",
        response="好的，我换成%s了" % label,
    )
