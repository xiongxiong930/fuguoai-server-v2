"""家庭知识录入管理 API（/api/v1/family-knowledge）。

零侵入接入：由 fuguoai_core.api.registry 自动发现并挂载，不改动 http_server 既有路由，
符合《长期维护更新计划》feature=family_knowledge 约定。让小程序主动录入/管理"家里的事"，
与维度⑤对话自动抽取（family_rag.extract_async）互补：自动沉淀 + 主动录入 双通道。

接口（前缀 /api/v1；[用户态守卫] 复用 core.guards.api_guard 小程序 JWT）
- GET    /api/v1/family-knowledge/{device_id}           列出该设备全部家庭知识（不含向量）
- POST   /api/v1/family-knowledge/{device_id}           新增/更新一条（body: content 必填, category?, tags?）
- DELETE /api/v1/family-knowledge/{device_id}           删除一条（query: fact_id）
- DELETE /api/v1/family-knowledge/{device_id}/all      清空全部（body: {"confirm":"YES"}）
- GET    /api/v1/family-knowledge/{device_id}/schema    类别元数据（前端渲染录入表单用）
- GET    /api/v1/family-knowledge/{device_id}/conflicts 列出潜在矛盾分组（去重双向对，含双方 clean fact）
- POST   /api/v1/family-knowledge/{device_id}/resolve   处置一条矛盾（body: fact_id 必填, strategy=keep_both|merge|override, resolver?）
- GET    /api/v1/family-knowledge/{device_id}/corrections 列出待核纠错候选（纠错闭环人工闸门）
- POST   /api/v1/family-knowledge/{device_id}/corrections/approve 人工确认转正（body: fact_id 必填, supersede?）
- GET    /api/v1/family-knowledge/{device_id}/deletion-certificate   出具删除证明（哈希链+HMAC，含签名状态）
- POST   /api/v1/family-knowledge/{device_id}/deletion-certificate/verify  离线校验凭证（body: certificate）
- GET    /api/v1/family-knowledge/{device_id}/export      导出家庭记忆（事实/矛盾/纠错，不含向量）
          ↑ 含 provenance_summary（明说/抽取分布）+ erasure_audit/log（擦除审计摘要与明细）
- GET    /api/v1/family-knowledge/{device_id}/open-loops   列出待办与承诺（12-08，状态层，不进召回）
- POST   /api/v1/family-knowledge/{device_id}/open-loops   登记承诺（body: content/object/due_at）
- POST   /api/v1/family-knowledge/{device_id}/open-loops/{fact_id}/status  状态流转 open|done|broken

可核查可擦除链（2026-11-29）：每条事实带 provenance/confidence/source_query；DELETE /
DELETE all 记 append-only 擦除审计（删了什么/谁删的/何时/来源），导出可见摘要与明细。

设计要点
--------
- 设备归属：复用 DeviceBindingStore + normalize_device_id，与 persona_routes / devices_routes 同一套守卫；
  非本人/不存在统一 404，不泄露设备存在性。
- 存储 key：normalize_device_id 后的规范形态，与 connection.py:291 self.device_id 一致。
- 数据层：直接复用维度⑤ FamilyRAG（list_facts/upsert_fact/remove_fact/clear），
  文件层 data/family_rag/{device_id}.json；下一轮对话相关召回即生效，无需重启。
- POST 相同 content 视为同一条（sha1 同 id），更新其类别/标签，不新增副本。
- enabled 未开启时 GET 返回空列表、POST/DELETE 返回 503。
"""

import json
import logging

from aiohttp import web

from fuguoai_core.api.registry import register_routes
from fuguoai_core.guards import api_guard
from fuguoai_core.device_access import DeviceBindingStore
from fuguoai_core.utils.util import normalize_device_id
from fuguoai_core.utils.family_rag import get_family_rag
from fuguoai_core.utils.metrics import METRICS
from fuguoai_core.utils.memory_erasure_audit import (
    record_erasure, read_audit as read_erasure_audit, audit_summary as erasure_summary,
)
from fuguoai_core.utils.erase_device_data import erase_device_data
from fuguoai_core.utils.deletion_certificate import build_certificate, verify_certificate


TAG = "family_knowledge_routes"
logger = logging.getLogger(TAG)


def _operator(request) -> str:
    """取擦除操作者身份；已鉴权过（_resolve），这里只取 user_id/openid 用于审计。"""
    try:
        user = api_guard(request)
        if isinstance(user, web.Response):
            return ""
        return str((user or {}).get("user_id") or (user or {}).get("openid") or "")[:80]
    except Exception:
        return ""


# 类别元信息（供小程序渲染家庭知识录入表单）
_CATEGORY_META = {
    "family": {"label": "家庭成员", "hint": "如「爷爷、女儿小美」"},
    "pet": {"label": "宠物", "hint": "如「猫叫咪咪，橘猫」"},
    "habit": {"label": "生活习惯", "hint": "如「每天晚饭后散步」"},
    "schedule": {"label": "日程", "hint": "如「周三有钢琴课」"},
    "preference": {"label": "偏好", "hint": "如「不爱吃香菜」"},
    "item": {"label": "物品位置", "hint": "如「药箱在客厅抽屉」"},
    "health": {"label": "健康", "hint": "如「爸爸对花粉过敏」"},
    "commitment": {"label": "待办与承诺", "hint": "如「答应周末带女儿去公园」；不进对话召回，仅在待办清单可见"},
    "other": {"label": "其他", "hint": "其他家庭事实"},
}


def _dumps(o):
    return json.dumps(o, ensure_ascii=False)


def _add_cors(request, resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, DELETE, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "content-type, authorization"
    return resp


def _err(status, message):
    return web.json_response(
        {"code": status, "message": message}, status=status, dumps=_dumps
    )


def _ok(data):
    return web.json_response({"ok": True, "data": data}, dumps=_dumps)


def _resolve(request, raw_device_id):
    """鉴权 + 归属校验。返回 (err_response, canonical_did)；非本人/不存在统一 404。"""
    user = api_guard(request)
    if isinstance(user, web.Response):
        return user, None
    uid = (user or {}).get("user_id") or (user or {}).get("openid")
    did = normalize_device_id(raw_device_id)
    try:
        binding = DeviceBindingStore()
        for d in binding.list_all():
            if normalize_device_id(d.get("device_id", "")) == did:
                if d.get("user_id") == uid:
                    return None, did
                return _err(404, "设备不存在或无权访问"), None
    except Exception as e:
        logger.error(f"家庭知识归属查询失败: {e}")
        return _err(500, "归属查询失败"), None
    return _err(404, "设备不存在或无权访问"), None


def _relationship_status(did):
    """导出用交互边界摘要；状态层异常时给 default，绝不影响导出主流程。"""
    try:
        from fuguoai_core.utils.interaction_boundary import status
        return status(did)
    except Exception:
        return {"status": "active", "quiet": False}


def _memory_state_summary(did, store):
    """导出用记忆状态摘要；异常时给 default，绝不影响导出主流程。"""
    try:
        return store.memory_state_snapshot(did)
    except Exception:
        return {"counts": {}, "edges": 0, "stale": 0, "total": 0}


def _store_or_err():
    store = get_family_rag()
    if store is None:
        return None, _err(503, "family_rag 模块未初始化")
    return store, None


def _inc_api(method, did):
    if METRICS:
        try:
            METRICS.inc(
                "fuguoai_family_knowledge_api_total",
                labels={"method": method, "device_id": did or "unknown"},
            )
        except Exception:
            pass


async def handle_list(request):
    """GET /api/v1/family-knowledge/{device_id} —— 列出全部家庭知识（不含向量）。"""
    err, did = _resolve(request, request.match_info["device_id"])
    if err:
        return err
    store, e = _store_or_err()
    if e:
        return e
    _inc_api("GET", did)
    try:
        facts = store.list_facts(did)
    except Exception as ex:
        logger.error(f"家庭知识读取失败 device={did}: {ex}")
        return _err(500, "读取失败")
    return _add_cors(request, _ok({
        "device_id": did,
        "enabled": store.enabled,
        "facts": facts,
    }))


async def handle_post(request):
    """POST /api/v1/family-knowledge/{device_id} —— 新增/更新一条。"""
    err, did = _resolve(request, request.match_info["device_id"])
    if err:
        return err
    store, e = _store_or_err()
    if e:
        return e
    if not store.enabled:
        return _err(503, "FamilyRAG 未启用")
    try:
        body = await request.json()
    except Exception:
        return _err(400, "请求体须为 JSON")
    if not isinstance(body, dict):
        return _err(400, "请求体须为对象")
    content = body.get("content")
    if not isinstance(content, str) or len(content.strip()) < 2:
        return _err(400, "content 须为至少 2 个字的字符串")
    category = body.get("category")
    if category is not None and not isinstance(category, str):
        return _err(400, "category 须为字符串")
    tags = body.get("tags")
    if tags is not None and not isinstance(tags, (list, str)):
        return _err(400, "tags 须为数组或逗号分隔字符串")
    try:
        fact = store.upsert_fact(did, content.strip(), category or "", tags)
    except Exception as ex:
        logger.error(f"家庭知识录入失败 device={did}: {ex}")
        return _err(500, "录入失败")
    if fact is None:
        return _err(500, "录入失败（embedding 异常）")
    _inc_api("POST", did)
    return _add_cors(request, _ok({"device_id": did, "fact": fact}))


async def handle_delete(request):
    """DELETE /api/v1/family-knowledge/{device_id}?fact_id=xxx —— 删除一条。"""
    err, did = _resolve(request, request.match_info["device_id"])
    if err:
        return err
    store, e = _store_or_err()
    if e:
        return e
    if not store.enabled:
        return _err(503, "FamilyRAG 未启用")
    fact_id = request.query.get("fact_id", "").strip()
    if not fact_id:
        return _err(400, "query 参数 fact_id 必填")
    # 删前取快照用于擦除审计（可核查：删了什么/来源/谁删的/何时）。异常不影响删除。
    try:
        erased = [store._clean_fact(f) for f in store.list_facts(did)
                  if f.get("id") == fact_id]
    except Exception:
        erased = []
    try:
        removed = store.remove_fact(did, fact_id)
    except Exception as ex:
        logger.error(f"家庭知识删除失败 device={did}: {ex}")
        return _err(500, "删除失败")
    if not removed:
        return _err(404, "该家庭知识不存在")
    record_erasure(did, _operator(request), "delete", erased)
    _inc_api("DELETE", did)
    return _add_cors(request, _ok({"device_id": did, "removed": True}))


async def handle_clear(request):
    """DELETE /api/v1/family-knowledge/{device_id}/all —— 清空全部（需 confirm）。"""
    err, did = _resolve(request, request.match_info["device_id"])
    if err:
        return err
    store, e = _store_or_err()
    if e:
        return e
    if not store.enabled:
        return _err(503, "FamilyRAG 未启用")
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict) or body.get("confirm") != "YES":
        return _err(400, "清空需 body 携带 {\"confirm\":\"YES\"}")
    # 清空前取全部事实快照用于擦除审计（批量擦除同样可核查）。异常不影响清空。
    try:
        erased = [store._clean_fact(f) for f in store.list_facts(did)]
    except Exception:
        erased = []
    try:
        n = store.clear(did)
    except Exception as ex:
        logger.error(f"家庭知识清空失败 device={did}: {ex}")
        return _err(500, "清空失败")
    record_erasure(did, _operator(request), "clear", erased)
    # 跨模块擦除半径：清空家庭记忆时同步清理该设备在各 sidecar 的数据副本。
    # 双重 fail-soft：erase_device_data 内部已吞异常，这里再包一层兜底，
    # 即使级联调用本身抛错也不阻断主清空；结果随响应返回供核查"副本删干净了吗"。
    try:
        cascade = erase_device_data(did, _operator(request), "clear")
    except Exception as ex:
        logger.error(f"跨模块擦除半径失败 device={did}: {ex}")
        cascade = {"device_id": did, "results": {}, "total": 0,
                   "errors": ["cascade_unexpected"]}
    _inc_api("DELETE_ALL", did)
    return _add_cors(request, _ok({
        "device_id": did, "removed": n, "cascade": cascade,
    }))


async def handle_schema(request):
    """GET /api/v1/family-knowledge/{device_id}/schema —— 类别元数据（静态，需登录，无需归属）。"""
    user = api_guard(request)
    if isinstance(user, web.Response):
        return user
    return _add_cors(request, _ok({
        "categories": _CATEGORY_META,
    }))


async def handle_conflicts(request):
    """GET /api/v1/family-knowledge/{device_id}/conflicts —— 列出潜在矛盾分组（去重双向对）。

    返回 {"conflicts":[{"pair":[id_a,id_b],"facts":[clean_a,clean_b]}, ...]}；
    facts 含 conflict/resolved/resolution 等字段，供管理界面复核。零 token。
    """
    err, did = _resolve(request, request.match_info["device_id"])
    if err:
        return err
    store, e = _store_or_err()
    if e:
        return e
    _inc_api("GET_CONFLICTS", did)
    try:
        groups = store.get_conflicts(did)
    except Exception as ex:
        logger.error(f"家庭知识矛盾查询失败 device={did}: {ex}")
        return _err(500, "查询失败")
    return _add_cors(request, _ok({
        "device_id": did,
        "conflicts": groups,
    }))


async def handle_resolve(request):
    """POST /api/v1/family-knowledge/{device_id}/resolve —— 人工/自动处置一条矛盾（零 token，不静默删/覆盖）。

    body: {"fact_id":str(必填), "strategy":keep_both|merge|override(默认 keep_both), "resolver":str(默认 human)}
    """
    err, did = _resolve(request, request.match_info["device_id"])
    if err:
        return err
    store, e = _store_or_err()
    if e:
        return e
    if not store.enabled:
        return _err(503, "FamilyRAG 未启用")
    try:
        body = await request.json()
    except Exception:
        return _err(400, "请求体须为 JSON")
    if not isinstance(body, dict):
        return _err(400, "请求体须为对象")
    fact_id = body.get("fact_id")
    if not isinstance(fact_id, str) or not fact_id.strip():
        return _err(400, "fact_id 必填")
    strategy = body.get("strategy") or "keep_both"
    if strategy not in ("keep_both", "merge", "override"):
        return _err(400, "strategy 须为 keep_both|merge|override")
    resolver = body.get("resolver") or "human"
    try:
        ok = store.resolve_conflict(did, fact_id.strip(), strategy, resolver)
    except Exception as ex:
        logger.error(f"家庭知识矛盾处置失败 device={did}: {ex}")
        return _err(500, "处置失败")
    if not ok:
        return _err(404, "该家庭知识不存在或无冲突可处置")
    _inc_api("RESOLVE", did)
    return _add_cors(request, _ok({
        "device_id": did,
        "fact_id": fact_id.strip(),
        "strategy": strategy,
        "resolved": True,
    }))


async def handle_list_pending_corrections(request):
    """GET /api/v1/family-knowledge/{device_id}/corrections —— 列出待核纠错候选。

    纠错记忆闭环的人工闸门：候选 active=False、不进正式召回，供人工在此复核。
    返回 {"corrections":[{...pending_correction=True...}, ...]}。零 token。
    """
    err, did = _resolve(request, request.match_info["device_id"])
    if err:
        return err
    store, e = _store_or_err()
    if e:
        return e
    _inc_api("GET_CORRECTIONS", did)
    try:
        pending = store.list_pending_corrections(did)
    except Exception as ex:
        logger.error(f"纠错候选查询失败 device={did}: {ex}")
        return _err(500, "查询失败")
    return _add_cors(request, _ok({
        "device_id": did,
        "corrections": pending,
    }))


async def handle_approve_correction(request):
    """POST /api/v1/family-knowledge/{device_id}/corrections/approve —— 人工确认转正。

    body: {"fact_id":str(必填), "supersede":bool(默认 true)}
    - 仅 pending_correction=True 的候选可被转正（普通事实返回 404，防误操作）；
    - supersede=true 软淘汰对端旧事实（active=False，可回退），避免新旧同进 prompt 打架。
    零 token；人工显式调用，绝不自动生效。
    """
    err, did = _resolve(request, request.match_info["device_id"])
    if err:
        return err
    store, e = _store_or_err()
    if e:
        return e
    if not store.enabled:
        return _err(503, "FamilyRAG 未启用")
    try:
        body = await request.json()
    except Exception:
        return _err(400, "请求体须为 JSON")
    if not isinstance(body, dict):
        return _err(400, "请求体须为对象")
    fact_id = body.get("fact_id")
    if not isinstance(fact_id, str) or not fact_id.strip():
        return _err(400, "fact_id 必填")
    supersede = body.get("supersede", True)
    if not isinstance(supersede, bool):
        return _err(400, "supersede 须为布尔值")
    try:
        ok = store.approve_correction(did, fact_id.strip(), supersede)
    except Exception as ex:
        logger.error(f"纠错候选转正失败 device={did}: {ex}")
        return _err(500, "转正失败")
    if not ok:
        return _err(404, "该纠错候选不存在或已被处置")
    _inc_api("APPROVE_CORRECTION", did)
    # ── 方向D：人工确认的事实，计入受保护候选（默认关时 no-op）──
    try:
        from fuguoai_core.utils import ability_erosion as ae
        ae.protect_confirmed(None, did, fact_id.strip(), "correction_approve")
    except Exception:
        pass
    return _add_cors(request, _ok({
        "device_id": did,
        "fact_id": fact_id.strip(),
        "supersede": supersede,
        "approved": True,
    }))


# ── 未兑现承诺 / 待办状态层（12-08，零 token、不进召回） ──────────────
async def handle_open_loops_list(request):
    """GET /api/v1/family-knowledge/{device_id}/open-loops —— 列出待办与承诺。"""
    err, did = _resolve(request, request.match_info["device_id"])
    if err:
        return err
    store, e = _store_or_err()
    if e:
        return e
    _inc_api("OPEN_LOOPS", did)
    status = (request.query.get("status") or "").strip()
    loops = store.list_open_loops(did, status)
    summary = {
        "open": sum(1 for f in loops if f.get("open_loop", {}).get("status") == "open"),
        "done": sum(1 for f in loops if f.get("open_loop", {}).get("status") == "done"),
        "broken": sum(1 for f in loops if f.get("open_loop", {}).get("status") == "broken"),
    }
    return _add_cors(request, _ok({
        "device_id": did, "open_loops": loops, "summary": summary,
    }))


async def handle_open_loops_add(request):
    """POST /api/v1/family-knowledge/{device_id}/open-loops —— 登记一条承诺/待办。"""
    err, did = _resolve(request, request.match_info["device_id"])
    if err:
        return err
    store, e = _store_or_err()
    if e:
        return e
    if not store.enabled:
        return _err(503, "FamilyRAG 未启用")
    try:
        body = await request.json()
    except Exception:
        return _err(400, "请求体须为 JSON")
    if not isinstance(body, dict):
        return _err(400, "请求体须为对象")
    content = body.get("content")
    if not isinstance(content, str) or len(content.strip()) < 2:
        return _err(400, "content 须为至少 2 个字的字符串")
    try:
        fact = store.add_open_loop(
            did, content.strip(),
            object_name=str(body.get("object") or "")[:80],
            due_at=body.get("due_at") or 0,
            source_turn_id=str(body.get("source_turn_id") or "")[:128],
            source_query=str(body.get("source_query") or "")[:200],
        )
    except Exception as ex:
        logger.error(f"承诺登记失败 device={did}: {ex}")
        return _err(500, "登记失败")
    if fact is None:
        return _err(500, "登记失败（embedding 异常）")
    _inc_api("OPEN_LOOP_ADD", did)
    return _add_cors(request, _ok({"device_id": did, "fact": fact}))


async def handle_open_loops_update(request):
    """POST .../open-loops/{fact_id}/status —— 承诺状态流转 done/broken/重开 open。"""
    err, did = _resolve(request, request.match_info["device_id"])
    if err:
        return err
    store, e = _store_or_err()
    if e:
        return e
    if not store.enabled:
        return _err(503, "FamilyRAG 未启用")
    try:
        body = await request.json()
    except Exception:
        return _err(400, "请求体须为 JSON")
    if not isinstance(body, dict):
        return _err(400, "请求体须为对象")
    status = body.get("status")
    if status not in ("open", "done", "broken"):
        return _err(400, "status 须为 open|done|broken")
    fact_id = request.match_info.get("fact_id", "").strip()
    if not fact_id:
        return _err(400, "fact_id 必填")
    try:
        fact = store.update_open_loop(did, fact_id, status)
    except Exception as ex:
        logger.error(f"承诺状态更新失败 device={did}: {ex}")
        return _err(500, "更新失败")
    if fact is None:
        return _err(404, "该承诺不存在或非承诺条目")
    _inc_api("OPEN_LOOP_UPDATE", did)
    return _add_cors(request, _ok({"device_id": did, "fact": fact}))


async def handle_export(request):
    """GET /api/v1/family-knowledge/{device_id}/export —— 导出可读家庭记忆。

    只读、不含向量/密钥，供用户备份、审阅与合规使用。矛盾/纠错也一并导出，
    让用户看到"它记住了什么、哪里对不上、改了什么"。
    """
    err, did = _resolve(request, request.match_info["device_id"])
    if err:
        return err
    store, e = _store_or_err()
    if e:
        return e
    _inc_api("EXPORT", did)
    try:
        facts = [store._clean_fact(f) for f in store.list_facts(did)]
        conflicts = store.get_conflicts(did) or []
        corrections = [store._clean_fact(f) for f in store.list_pending_corrections(did)]
    except Exception as ex:
        logger.error(f"家庭记忆导出失败 device={did}: {ex}")
        return _err(500, "导出失败")
    return _add_cors(request, _ok({
        "device_id": did,
        "facts": facts,
        "conflicts": conflicts,
        "corrections": corrections,
        # 可核查汇总：来源分布（明说/抽取）+ 历史擦除审计摘要。
        # 逐条 provenance/confidence 已在每条 fact 内（_clean_fact）。
        "provenance_summary": {
            "explicit": sum(1 for f in facts if f.get("provenance") == "explicit"),
            "inferred": sum(1 for f in facts if f.get("provenance") == "inferred"),
            "total": len(facts),
        },
        "erasure_audit": erasure_summary(did),
        "erasure_log": read_erasure_audit(did, limit=50),
        # 交互边界：终止/暂停状态随导出可见（用户有权知道自己被挂起了什么）
        "relationship": _relationship_status(did),
        # 记忆状态层：历史/隐藏/stale 计数（用户有权知道自己记了什么、哪些被更正）
        "memory_state": _memory_state_summary(did, store),
        # 未兑现承诺/待办（12-08）：用户可见可勾选完成；永不进对话召回
        "open_loops": store.list_open_loops(did),
    }))


async def handle_deletion_certificate(request):
    """GET /api/v1/family-knowledge/{device_id}/deletion-certificate。

    对外出具删除证明：只含哈希链/计数/时间窗，不含事实原文；未配置签名密钥时
    如实返回 signature=null（不伪造可信度）。用户态 + 设备归属守卫同导出接口。
    """
    err, did = _resolve(request, request.match_info["device_id"])
    if err:
        return err
    _inc_api("DELETION_CERT", did)
    try:
        cert = build_certificate(did)
    except Exception as ex:
        logger.error(f"删除证明生成失败 device={did}: {ex}")
        return _err(500, "删除证明生成失败")
    note = ("已签名，可用 /deletion-certificate/verify 离线校验；当前范围=家庭记忆擦除审计"
            if cert.get("signature") else
            "未配置签名密钥：证书仅含哈希链校验，无服务端签名；当前范围=家庭记忆擦除审计")
    return _add_cors(request, _ok({"device_id": did, "certificate": cert, "note": note}))


async def handle_verify_deletion_certificate(request):
    """POST .../deletion-certificate/verify —— 按当前审计重算并校验凭证。"""
    err, did = _resolve(request, request.match_info["device_id"])
    if err:
        return err
    try:
        body = await request.json()
    except Exception:
        body = {}
    cert = (body or {}).get("certificate") if isinstance(body, dict) else None
    _inc_api("DELETION_CERT_VERIFY", did)
    result = verify_certificate(cert, device_id=did)
    return _add_cors(request, _ok({"device_id": did, "verification": result}))


async def handle_options(request):
    return _add_cors(request, web.Response(status=204))


@register_routes
def register(app):
    app.router.add_get("/api/v1/family-knowledge/{device_id}", handle_list)
    app.router.add_post("/api/v1/family-knowledge/{device_id}", handle_post)
    app.router.add_delete("/api/v1/family-knowledge/{device_id}", handle_delete)
    app.router.add_delete("/api/v1/family-knowledge/{device_id}/all", handle_clear)
    app.router.add_get("/api/v1/family-knowledge/{device_id}/schema", handle_schema)
    app.router.add_get("/api/v1/family-knowledge/{device_id}/conflicts", handle_conflicts)
    app.router.add_post("/api/v1/family-knowledge/{device_id}/resolve", handle_resolve)
    app.router.add_get("/api/v1/family-knowledge/{device_id}/corrections", handle_list_pending_corrections)
    app.router.add_post("/api/v1/family-knowledge/{device_id}/corrections/approve", handle_approve_correction)
    app.router.add_get("/api/v1/family-knowledge/{device_id}/open-loops", handle_open_loops_list)
    app.router.add_post("/api/v1/family-knowledge/{device_id}/open-loops", handle_open_loops_add)
    app.router.add_post("/api/v1/family-knowledge/{device_id}/open-loops/{fact_id}/status", handle_open_loops_update)
    app.router.add_get("/api/v1/family-knowledge/{device_id}/export", handle_export)
    app.router.add_get("/api/v1/family-knowledge/{device_id}/deletion-certificate", handle_deletion_certificate)
    app.router.add_post("/api/v1/family-knowledge/{device_id}/deletion-certificate/verify", handle_verify_deletion_certificate)
    app.router.add_options("/api/v1/family-knowledge/{device_id}", handle_options)
    app.router.add_options("/api/v1/family-knowledge/{device_id}/all", handle_options)
    app.router.add_options("/api/v1/family-knowledge/{device_id}/schema", handle_options)
    app.router.add_options("/api/v1/family-knowledge/{device_id}/conflicts", handle_options)
    app.router.add_options("/api/v1/family-knowledge/{device_id}/resolve", handle_options)
    app.router.add_options("/api/v1/family-knowledge/{device_id}/corrections", handle_options)
    app.router.add_options("/api/v1/family-knowledge/{device_id}/corrections/approve", handle_options)
    app.router.add_options("/api/v1/family-knowledge/{device_id}/export", handle_options)
    app.router.add_options("/api/v1/family-knowledge/{device_id}/deletion-certificate", handle_options)
    app.router.add_options("/api/v1/family-knowledge/{device_id}/deletion-certificate/verify", handle_options)
