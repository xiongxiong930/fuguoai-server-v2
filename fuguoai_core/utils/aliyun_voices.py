"""阿里云百炼 CosyVoice-v3-flash 音色目录（唯一真源）。

2026-12-10 实测：用现有 key（ws-uiwtpqifijff2d0w / beijing）逐一调用
/api/v1/services/audio/tts/SpeechSynthesizer 验证。27 个候选里 25 个返回
非空 PCM；longhuohuo_v3 / longchuanshu_v3 是「多模态交互开发套件专属音色」，
当前 key 无权限（HTTP400 InvalidParameter），故不列出。

方言说明：
- 独立方言音色：longjiaxin_v3/longjiayi_v3/longanyue_v3（粤语）、
  longlaotie_v3（东北话）、longshange_v3（陕西话）、longanmin_v3（闽南话）。
- 另用 longanhuan_v3 + instruction「请用<方言>表达。」扩展 8 种方言，
  voice ID 格式 `longanhuan_v3@四川话`，由 aliyun provider 解析出 voice+instruction。
  2026-12-10 实测 8 种方言均返回非空 PCM；普通话/武汉话/天津话/上海话等
  返回 HTTP400（不支持），故不列。武汉话阿里云确实没有。

任何 consumer（tts_truth / voice_routes / tts_audition_routes）都从这里取，
避免多处硬编码漂移导致「白名单有、实际无权限」或反过来漏列。
"""

# label 里的括号标注方言/特质，直接用于小程序下拉显示。
VOICES = {
    # ── 原有 6 个（社交陪伴 + 童声标杆）──
    "longanqin_v3": "琴琴·温柔女声",
    "longanhuan_v3": "欢欢·活泼女声",
    "longlaoyi_v3": "老姨·慈祥女声",
    "longanwen_v3": "文文·知性女声",
    "longanyang": "洋洋·阳光男声",
    "longhuhu_v3": "虎虎·女童声",
    # ── 方言（实测可用，重点新增）──
    "longjiaxin_v3": "嘉欣·优雅粤语女",
    "longjiayi_v3": "嘉怡·知性粤语女",
    "longanyue_v3": "安粤·欢脱粤语男",
    "longlaotie_v3": "老铁·东北话男",
    "longshange_v3": "陕哥·陕西话男",
    "longanmin_v3": "安闽·闽南话女",
    # ── 童声 / 儿童故事机 ──
    "longpaopao_v3": "泡泡·飞天童声",
    "longjielidou_v3": "杰力豆·顽皮男童",
    "longxian_v3": "龙仙·豪放女童",
    "longling_v3": "龙铃·稚气女童",
    "longshanshan_v3": "闪闪·戏剧童声",
    "longniuniu_v3": "牛牛·阳光男童",
    "longwangwang_v3": "汪汪·台湾少年音",
    # ── 特色：诗词 / 助手 / 陪伴 ──
    "longfei_v3": "龙飞·热血磁性男（诗词朗诵）",
    "longxiaochun_v3": "小淳·知性积极女",
    "longxiaoxia_v3": "小夏·沉稳权威女",
    "longyumi_v3": "YUMI·正经青年女",
    "longanyun_v3": "安昀·居家暖男",
    "longanshuo_v3": "安朔·干净清爽男",
    # ── Instruct 方言（longanhuan_v3 + instruction，2026-12-10 实测通过）──
    "longanhuan_v3@四川话": "欢欢·四川话",
    "longanhuan_v3@东北话": "欢欢·东北话",
    "longanhuan_v3@广东话": "欢欢·广东话",
    "longanhuan_v3@陕西话": "欢欢·陕西话",
    "longanhuan_v3@山东话": "欢欢·山东话",
    "longanhuan_v3@湖南话": "欢欢·湖南话",
    "longanhuan_v3@河南话": "欢欢·河南话",
    "longanhuan_v3@安徽话": "欢欢·安徽话",
}

DEFAULT_VOICE = "longanqin_v3"
MODEL = "cosyvoice-v3-flash"
SAMPLE_RATE = 24000

# 当前 key 无权限（套件专属），明确记录避免有人再加回去。
BLOCKED = ("longhuohuo_v3", "longchuanshu_v3")

# 方言 instruct 写法：voice ID 用 `音色@方言` 编码，provider 解析后传 input.instruction。
# 实测有效的 8 种；武汉话/普通话/天津话/上海话/南京话/北京话均 HTTP400（不支持）。
DIALECT_INSTRUCT = {
    "四川话": "请用四川话表达。",
    "东北话": "请用东北话表达。",
    "广东话": "请用广东话表达。",
    "陕西话": "请用陕西话表达。",
    "山东话": "请用山东话表达。",
    "湖南话": "请用湖南话表达。",
    "河南话": "请用河南话表达。",
    "安徽话": "请用安徽话表达。",
}
DIALECT_VOICE = "longanhuan_v3"  # 唯一支持 instruct 方言的系统音色


def split_voice(raw):
    """把 `longanhuan_v3@四川话` 解析成 (voice, instruction)。无 @ 时 instruction 为 None。"""
    s = str(raw or "").strip()
    if "@" not in s:
        return s, None
    voice, dialect = s.split("@", 1)
    voice = voice.strip()
    dialect = dialect.strip()
    instruction = DIALECT_INSTRUCT.get(dialect)
    # 未支持方言：保留音色、丢弃 instruction，避免整句 HTTP400 静音。
    return voice, instruction


def pairs():
    """返回 [(id, label), ...]，顺序即小程序下拉顺序。"""
    return list(VOICES.items())
