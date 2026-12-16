"""BrandKB 设备→租户解析与隔离回归（和平里知识库进对话链路的前置条件）。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fuguoai_core.utils.brand_kb import (  # noqa: E402
    BrandKB,
    resolve_tenant_id,
    resolve_tool_triggers,
)


def test_default_config_zero_behavior_change():
    assert resolve_tenant_id({}) == "default"
    assert resolve_tenant_id({"BrandKB": {"tenant_id": "default"}}, "dev-x") == "default"
    assert resolve_tool_triggers({}) == []


def test_device_tenant_map_and_tool_triggers():
    cfg = {
        "BrandKB": {
            "tenant_id": "default",
            "device_tenant_map": {"dev-hepingli-01": "hepingli"},
            "tool_triggers": ["和平里街道", "和和"],
        }
    }
    assert resolve_tenant_id(cfg, "dev-hepingli-01") == "hepingli"
    # 其他设备不被串到甲方租户
    assert resolve_tenant_id(cfg, "dev-other") == "default"
    # 命中租户时，租户名自动成为工具门控词
    assert set(resolve_tool_triggers(cfg, "dev-hepingli-01")) == {"和平里街道", "和和", "hepingli"}
    # 默认设备只拿到显式配置的词，不会拿到 hepingli
    assert set(resolve_tool_triggers(cfg, "dev-other")) == {"和平里街道", "和和"}


def _fake_kb(docs):
    kb = object.__new__(BrandKB)
    kb.enabled = True
    kb.top_k = 3
    kb.min_score = 0.0
    kb.rel_gap = 0.0
    kb._emb_type = "fake"
    kb._get_mem = lambda: {"docs": docs}

    class _Emb:
        def embed(self, texts):
            return [[1.0, 0.0] for _ in texts]

    kb.embedding = _Emb()
    return kb


def test_render_core_tenant_isolation():
    docs = [
        {"id": "d1", "title": "复果身份", "text": "复果品牌", "category": "core",
         "status": "published", "tenant_id": "default", "ts": 1},
        {"id": "d2", "title": "和平里身份", "text": "和平里街道", "category": "core",
         "status": "published", "tenant_id": "hepingli", "ts": 2},
    ]
    kb = _fake_kb(docs)
    assert "复果身份" in kb.render_core("default")
    assert "和平里身份" not in kb.render_core("default")
    assert "和平里身份" in kb.render_core("hepingli")
    assert "复果身份" not in kb.render_core("hepingli")


def test_retrieve_tenant_isolation():
    docs = [
        {"id": "d1", "title": "复果", "text": "复果", "status": "published",
         "tenant_id": "default", "vec": [1.0, 0.0], "emb_type": "fake", "weight": 1.0},
        {"id": "d2", "title": "和平里", "text": "和平里", "status": "published",
         "tenant_id": "hepingli", "vec": [1.0, 0.0], "emb_type": "fake", "weight": 1.0},
    ]
    kb = _fake_kb(docs)
    assert [d["title"] for d in kb.retrieve("街道", tenant_id="hepingli")] == ["和平里"]
    assert [d["title"] for d in kb.retrieve("街道", tenant_id="default")] == ["复果"]


def test_connection_wiring_anchor():
    """静态锚点：对话 core 注入与工具检索都不能漏传 tenant。"""
    root = Path(__file__).resolve().parents[1]
    conn = (root / "fuguoai_core" / "connection.py").read_text(encoding="utf-8")
    tool = (root / "fuguoai_plugins" / "functions" / "search_brand_kb.py").read_text(encoding="utf-8")
    assert "render_core(tenant_id=_tid)" in conn
    assert "bkb.retrieve(question, tenant_id=_tid)" in tool


def test_singleton_rebuilds_when_embedding_config_changes(monkeypatch):
    """12-16 事故锁：单例不能只热刷阈值，embedding 变了必须重建。

    旧实现首建若为 local（HTTP 路由空配置抢先），之后数据向量是 local-st，
    retrieve 因 emb_type 不匹配全跳过——知识库 40 条，模型一条用不上。
    """
    import fuguoai_core.utils.brand_kb as mod

    class _Emb:
        def __init__(self, key):
            self.type_key = key

        def embed(self, texts):
            return [[1.0, 0.0] for _ in texts]

    monkeypatch.setattr(mod, "_brand_kb", None)
    monkeypatch.setattr(mod, "_brand_kb_emb_sig", None)
    monkeypatch.setattr(mod, "create_embedding_instance", lambda t, c: _Emb(t))

    a = mod.get_brand_kb({"BrandKB": {"enabled": True, "embedding": {"type": "local"}}})
    assert a._emb_type == "local"

    b = mod.get_brand_kb({"BrandKB": {"enabled": True, "embedding": {"type": "local-st"}}})
    assert b is not a, "embedding 配置变化必须重建单例"
    assert b._emb_type == "local-st"

    c = mod.get_brand_kb({"BrandKB": {
        "enabled": True, "min_score": 0.5, "rel_gap": 0.15,
        "embedding": {"type": "local-st"},
    }})
    assert c is b, "embedding 未变时只热刷标量，不重复建实例"
    assert c.min_score == 0.5 and c.rel_gap == 0.15
