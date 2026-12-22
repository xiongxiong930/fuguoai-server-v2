# -*- coding: utf-8 -*-
"""两层租户结构：platforms（平台/我们直接租户）→ tenants（平台名下客户）。

2026-12-22：甄品汇=第一个平台租户，和平里=甄品汇名下第一个客户。
锁四件事：
① /tenant/list?platform=zhenpinhui 只返回该平台名下客户，不混入别的平台
② 不传 platform 时返回全部（向后兼容，老租户无 platform 字段照常列出）
③ appid 映射到平台时，/tenant/config?appid= 用 default_client 兜底到客户租户
④ 无 platforms 配置 / appid 直接映射租户时，行为与旧版完全一致
"""
import asyncio
import json

import pytest

from fuguoai_core.api import tenant_routes as routes


class _Req:
    def __init__(self, query):
        self.query = query


# 两层结构真值：甄品汇（平台）→ 和平里（客户）；另有别的平台和他的客户
RUNTIME = {
    "platforms": {
        "zhenpinhui": {
            "platform_name": "甄品汇",
            "appid": "wx-zhenpinhui",
            "default_client": "hepingli",
        },
        "otherplatform": {
            "platform_name": "别的平台",
            "appid": "wx-other",
            "default_client": "otherstreet",
        },
    },
    "appid_map": {
        "wx-zhenpinhui": "zhenpinhui",   # 映射到平台层（非租户）
        "wx-other": "otherplatform",
        "wx-direct-hepingli": "hepingli",  # 直接映射到租户（旧式）
    },
    "tenants": {
        "hepingli": {"tenant_name": "和平里街道", "brand_name": "和平里 · AI 玩偶",
                     "platform": "zhenpinhui"},
        "hedong": {"tenant_name": "河东街道", "brand_name": "河东 · AI 玩偶",
                   "platform": "zhenpinhui"},
        "otherstreet": {"tenant_name": "别家街道", "brand_name": "别家 · AI 玩偶",
                        "platform": "otherplatform"},
        "legacy": {"tenant_name": "老租户（无 platform 字段）"},
        "hidden": {"tenant_name": "隐藏", "platform": "zhenpinhui", "public_enabled": False},
    },
}


@pytest.fixture(autouse=True)
def _use_runtime(monkeypatch):
    monkeypatch.setattr(routes, "_runtime", lambda: RUNTIME)


def _list(query):
    return asyncio.run(routes._handle_list(_Req(query)))


def _config(query):
    return asyncio.run(routes._handle_config(_Req(query)))


def test_list_filters_by_platform():
    """① platform 过滤：只返回甄品汇名下客户，不混入别的平台/老租户/隐藏租户。"""
    resp = _list({"platform": "zhenpinhui"})
    assert resp.status == 200
    body = json.loads(resp.text)
    ids = [x["tenant_id"] for x in body["data"]["items"]]
    assert ids == ["hepingli", "hedong"], ids
    assert body["data"]["total"] == 2
    assert "otherstreet" not in ids and "legacy" not in ids and "hidden" not in ids


def test_list_without_platform_backward_compatible():
    """② 不传 platform：返回全部 public_enabled，老租户无 platform 字段照常列出。"""
    resp = _list({})
    body = json.loads(resp.text)
    ids = [x["tenant_id"] for x in body["data"]["items"]]
    assert ids == ["hepingli", "hedong", "otherstreet", "legacy"], ids
    assert "hidden" not in ids


def test_list_unknown_platform_returns_empty():
    """不存在的平台返回空列表（不报错、不返回全部）。"""
    resp = _list({"platform": "nonexistent"})
    body = json.loads(resp.text)
    assert body["data"]["items"] == []
    assert body["data"]["total"] == 0


def test_appid_mapped_to_platform_falls_back_to_default_client():
    """③ appid→平台时，用 default_client 兜底到客户租户，品牌配置取到客户。"""
    resp = _config({"appid": "wx-zhenpinhui"})
    assert resp.status == 200
    body = json.loads(resp.text)
    assert body["data"]["tenant_id"] == "hepingli"
    assert body["data"]["brand_name"] == "和平里 · AI 玩偶"

    # 别的平台兜底到它自己的客户
    resp2 = _config({"appid": "wx-other"})
    assert json.loads(resp2.text)["data"]["tenant_id"] == "otherstreet"


def test_appid_mapped_directly_to_tenant_unchanged():
    """④ appid 直接映射租户（旧式）行为不变。"""
    resp = _config({"appid": "wx-direct-hepingli"})
    assert resp.status == 200
    assert json.loads(resp.text)["data"]["tenant_id"] == "hepingli"


def test_no_platforms_config_backward_compatible(monkeypatch):
    """无 platforms 段的老配置：appid 映射租户照常，list 全量照常。"""
    old_runtime = {
        "appid_map": {"wx-old": "hepingli"},
        "tenants": {"hepingli": {"tenant_name": "和平里街道", "brand_name": "和平里"}},
    }
    monkeypatch.setattr(routes, "_runtime", lambda: old_runtime)
    resp = _config({"appid": "wx-old"})
    assert resp.status == 200
    assert json.loads(resp.text)["data"]["tenant_id"] == "hepingli"
    resp2 = _list({})
    assert [x["tenant_id"] for x in json.loads(resp2.text)["data"]["items"]] == ["hepingli"]


def test_unknown_appid_still_404(monkeypatch):
    """未知 appid 仍 404，兜底不误伤。"""
    monkeypatch.setattr(routes, "_runtime", lambda: RUNTIME)
    resp = _config({"appid": "wx-unknown"})
    assert resp.status == 404
