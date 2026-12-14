"""tts_truth + voice_routes 读真值验证（2026-12-10 音色映射 bug 回归）。

覆盖：
1. router.default 别名 → 真实 provider key（aliyun → AliyunTTS）
2. 设备级 provider/voice 覆盖优先
3. aliases / 大小写归一化
4. provider_voices：真值显式列表 > 已知白名单 > 单 voice 兜底
5. supported_providers 含真值独有的 AliyunTTS（修复模板缺键导致 422）
6. handle_get_options 返回真值 provider/voice 而非模板默认
"""
import asyncio
import os
import sys
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from fuguoai_core.utils import tts_truth as t

TRUTH = {
    "selected_module": {"TTS": "router"},
    "TTS": {
        "router": {"default": "aliyun", "routes": {"武汉": "cosyvoice"}},
        "AliyunTTS": {"voice": "longanqin_v3"},
        "TencentTTS": {"voice": 402001},
        "EdgeTTS": {"voice": "zh-CN-XiaoxiaoNeural"},
        " CosyVoice": {"voice": "spk"},
    },
}
TEMPLATE = {"TTS": {"EdgeTTS": {}, "TencentTTS": {}, "FlowTTS": {}}}


def test_resolver():
    p = t.effective_provider(TRUTH)
    assert p == "AliyunTTS", p
    assert t.effective_voice(TRUTH, p) == "longanqin_v3"
    # 别名归一化
    assert t.effective_provider(TRUTH, "aliyun") == "AliyunTTS"
    assert t.effective_provider(TRUTH, "tencent") == "TencentTTS"
    assert t.effective_provider(TRUTH, "AliyunTTS") == "AliyunTTS"
    # 非 router selected_module
    assert t.effective_provider({"selected_module": {"TTS": "TencentTTS"}}) == "TencentTTS"
    # 2026-12-10 实测 25 个可用音色（含 6 个方言），2 个套件专属无权限
    vs = dict(t.provider_voices(p, TRUTH))
    assert len(vs) >= 23 and "longanhuan_v3" in vs, vs
    for dialect in ("longjiaxin_v3", "longlaotie_v3", "longshange_v3", "longanmin_v3"):
        assert dialect in vs, dialect
    for blocked in ("longhuohuo_v3", "longchuanshu_v3"):
        assert blocked not in vs, blocked
    # 显式 voices 优先
    cfg2 = {"TTS": {"AliyunTTS": {"voice": "x", "voices": [{"id": "a", "label": "A"}]}}}
    assert t.provider_voices("AliyunTTS", cfg2) == [("a", "A")]
    # supported 含真值独有 AliyunTTS
    sup = t.supported_providers(TRUTH, TEMPLATE)
    assert "AliyunTTS" in sup and "TencentTTS" in sup and "router" not in sup, sup
    print("PASS resolver cases")


def test_multi_provider_catalog():
    """多服务商并行：阿里云+腾讯列出；Edge 保守默认不列，显式开启才列。"""
    cats = t.selectable_providers(TRUTH)
    ids = [c["id"] for c in cats]
    assert ids == ["AliyunTTS", "TencentTTS"], ids
    by_id = {c["id"]: c for c in cats}
    assert by_id["AliyunTTS"]["default_voice"] == "longanqin_v3"
    assert by_id["TencentTTS"]["default_voice"] == "402001"
    # 显式开启 Edge：配置段加 edge_selector_enabled: true
    with_edge = dict(TRUTH)
    with_edge["TTS"] = dict(TRUTH["TTS"])
    with_edge["TTS"]["EdgeTTS"] = dict(TRUTH["TTS"]["EdgeTTS"], edge_selector_enabled=True)
    with_edge_cats = t.selectable_providers(with_edge)
    edge_entry = [c for c in with_edge_cats if c["id"] == "EdgeTTS"][0]
    assert edge_entry["default_voice"] == "zh-CN-XiaoxiaoNeural"
    # 只列实测稳定出声的 4 个标准音色；方言音色 close 1007 不发音频已移除（12-14）
    assert len(edge_entry["voices"]) == 4, len(edge_entry["voices"])
    edge_ids = {v["id"] for v in edge_entry["voices"]}
    assert not any("liaoning" in v or "shaanxi" in v or "sichuan" in v for v in edge_ids)
    # 腾讯音色白名单已搬运到后端，不再只有当前一个 voice
    assert len(by_id["TencentTTS"]["voices"]) >= 30, len(by_id["TencentTTS"]["voices"])
    assert "403000" in {v["id"] for v in by_id["TencentTTS"]["voices"]}
    assert "CosyVoice" not in ids and "FlowTTS" not in ids
    # 没配的服务商不列
    assert [c["id"] for c in t.selectable_providers({"TTS": {"TencentTTS": {}}})] == ["TencentTTS"]
    print("PASS multi provider catalog")


def test_options_handler_truth():
    # stub config_holder.get_config 让 handler 读到真值
    import fuguoai_core.utils.config_holder as ch

    orig = ch.get_config
    ch.get_config = lambda: TRUTH
    # api_guard / store 需 stub：用最小请求对象，绕过鉴权与设备归属
    import fuguoai_core.api.voice_routes as vr

    orig_guard = vr.api_guard
    orig_store = vr.get_agent_config_store

    class FakeStore:
        def get_config(self, device_id):
            return {}  # 无设备覆盖

    vr.api_guard = lambda req: {"user_id": "u1"}
    vr.get_agent_config_store = lambda: FakeStore()

    class Req:
        query = {}
        headers = {}

    try:
        resp = asyncio.run(vr.handle_get_options(Req()))
        import json

        body = json.loads(resp.body)
        assert body["provider"] == "AliyunTTS", body
        assert body["default"] == "longanqin_v3", body
        assert len(body["voices"]) >= 23, body
        assert body["source"] == "runtime_config", body
        print("PASS handle_get_options truth:", body["provider"], body["default"], len(body["voices"]))
    finally:
        ch.get_config = orig
        vr.api_guard = orig_guard
        vr.get_agent_config_store = orig_store


if __name__ == "__main__":
    test_resolver()
    test_multi_provider_catalog()
    test_options_handler_truth()
    print("TTS_TRUTH_OK")
