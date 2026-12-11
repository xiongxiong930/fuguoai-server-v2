# -*- coding: utf-8 -*-
"""回归：知识库每轮按 query 注入长尾，不再只注 2 条 core。"""
import os, sys
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from fuguoai_core.utils.brand_kb import BrandKB


def _bkb():
    cfg = {"BrandKB": {"enabled": True, "top_k": 3, "min_score": 0.0, "rel_gap": 0.0,
                       "embedding": {"type": "local"}, "device_tenant_map": {}}}
    return BrandKB(cfg)


def _doc(id, title, text, cat, tenant, vec, emb):
    return {"id": id, "title": title, "text": text, "category": cat,
            "status": "published", "tenant_id": tenant, "vec": vec, "emb_type": emb,
            "tags": [], "ts": 0}


def test_render_for_query_injects_longtail():
    b = _bkb()
    emb = b._emb_type
    docs = [
        _doc("1", "街道身份", "和平里在东城区。", "core", "hepingli", [1.0, 0.0], emb),
        _doc("2", "地坛书店", "地坛公园内我在地坛书店2025年开张。", "longtail", "hepingli", [0.9, 0.1], emb),
        _doc("3", "别家租户", "造物工坊产品。", "longtail", "other", [1.0, 0.0], emb),
    ]
    b._get_mem = lambda: {"docs": docs}
    b.retrieve = lambda q, tenant_id=None, **kw: [docs[1], docs[2]]  # 地坛书店 + 别家
    core = b.render_core(tenant_id="hepingli")
    assert "街道身份" in core and "地坛书店" not in core
    full = b.render_for_query("地坛公园书店", tenant_id="hepingli")
    assert "街道身份" in full
    assert "地坛书店" in full, full
    assert "别家租户" not in full  # 租户隔离
    assert "造物工坊" not in full


def test_render_for_query_no_query_is_core_only():
    b = _bkb()
    emb = b._emb_type
    b._get_mem = lambda: {"docs": [
        _doc("1", "街道身份", "和平里在东城区。", "core", "hepingli", [1.0, 0.0], emb),
    ]}
    assert b.render_for_query("", tenant_id="hepingli") == b.render_core(tenant_id="hepingli")


def test_render_for_query_budget():
    b = _bkb()
    emb = b._emb_type
    b._get_mem = lambda: {"docs": [
        _doc("1", "街道身份", "和平里在东城区。", "core", "hepingli", [1.0, 0.0], emb),
        _doc("2", "长尾", "很长的内容" * 100, "longtail", "hepingli", [0.9, 0.1], emb),
    ]}
    out = b.render_for_query("和平里", tenant_id="hepingli", max_chars=100)
    assert "【品牌知识（相关）】" not in out  # 超预算，长尾被丢
    assert "街道身份" in out
