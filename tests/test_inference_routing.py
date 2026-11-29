"""升云判据：纯规则、零 token、只决策不执行。"""
import fuguoai_core.utils.inference_routing as ir

ON = {"inference_routing": {
    "enabled": True, "default_decision": "local", "local_max_chars": 40,
    "cloud_keywords": ["深入", "详细分析", "推理", "对比", "计算"],
    "tool_keywords": ["天气", "导航", "订票", "新闻", "翻译"],
    "privacy_keywords": ["隐私", "密码", "身份证", "病历"],
    "local_only_keywords": ["离线", "没网", "断网", "本地模式"],
}}
OFF = {"inference_routing": {"enabled": False}}


def test_disabled_is_noop():
    d = ir.decide(OFF, "帮我深入分析一下明天的天气")
    assert d["decision"] == "local" and d["reason"] == "disabled"
    assert d["enabled"] is False


def test_offline_flag_forces_local_even_with_cloud_keyword():
    d = ir.decide(ON, "离线状态下深入分析这个问题", offline=True)
    assert d["decision"] == "local" and d["reason"] == "offline_or_local_only"


def test_local_only_keyword():
    d = ir.decide(ON, "没网了，还能陪我聊吗")
    assert d["decision"] == "local" and d["reason"] == "offline_or_local_only"


def test_privacy_forces_local():
    d = ir.decide(ON, "我的身份证号码该怎么存才安全")
    assert d["decision"] == "local" and d["reason"] == "privacy"
    assert "不出域" in d["explanation"]


def test_tool_keyword_goes_cloud():
    d = ir.decide(ON, "明天武汉天气怎么样")
    assert d["decision"] == "cloud" and d["reason"] == "needs_tool"
    assert "外部连接器" in d["explanation"]


def test_deep_reasoning_goes_cloud():
    d = ir.decide(ON, "帮我详细分析一下这两个方案的优劣")
    assert d["decision"] == "cloud" and d["reason"] == "deep_reasoning"


def test_long_input_goes_cloud():
    d = ir.decide(ON, "说" * 60)
    assert d["decision"] == "cloud" and d["reason"] == "long_input"


def test_short_chat_defaults_local():
    d = ir.decide(ON, "今天开心")
    assert d["decision"] == "local" and d["reason"] == "default"
    assert d["explanation"]  # 可转话术


def test_privacy_beats_tool_when_both_present():
    # 隐私优先级高于工具：先判隐私不出域
    d = ir.decide(ON, "我的病历和身份证，帮我查天气")
    assert d["decision"] == "local" and d["reason"] == "privacy"
