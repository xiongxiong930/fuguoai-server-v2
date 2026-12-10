"""阿里云百炼 CosyVoice-v3-flash 音色目录（唯一真源）。

2026-12-10 实测：用现有 key（ws-uiwtpqifijff2d0w / beijing）逐一调用
/api/v1/services/audio/tts/SpeechSynthesizer 验证。27 个候选里 25 个返回
非空 PCM；longhuohuo_v3 / longchuanshu_v3 是「多模态交互开发套件专属音色」，
当前 key 无权限（HTTP400 InvalidParameter），故不列出。

方言说明：
- 独立方言音色：longjiaxin_v3/longjiayi_v3/longanyue_v3（粤语）、
  longlaotie_v3（东北话）、longshange_v3（陕西话）、longanmin_v3（闽南话）。
- longanhuan_v3 还支持 Instruct「请用<方言>表达。」切换 9 种方言，
  但我们的 provider 目前不传 instruct 参数，故此处只列独立方言音色。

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
}

DEFAULT_VOICE = "longanqin_v3"
MODEL = "cosyvoice-v3-flash"
SAMPLE_RATE = 24000

# 当前 key 无权限（套件专属），明确记录避免有人再加回去。
BLOCKED = ("longhuohuo_v3", "longchuanshu_v3")


def pairs():
    """返回 [(id, label), ...]，顺序即小程序下拉顺序。"""
    return list(VOICES.items())
