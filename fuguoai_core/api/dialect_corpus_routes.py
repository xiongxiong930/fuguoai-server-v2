"""方言标本库管理 API（/api/v1/dialect-corpus）。

零侵入接入：由 api.registry 自动发现并挂载。用户态守卫复用 core.guards.api_guard。
默认关（dialect_corpus.enabled=false）：读接口返回规范+空数据，写接口 503。

端点：
- GET  /api/v1/dialect-corpus/spec                    采集规范（可直接变方案/话术）
- GET  /api/v1/dialect-corpus/{dialect}/snapshot      能力快照
- GET  /api/v1/dialect-corpus/{dialect}/entries       语料条目
- POST /api/v1/dialect-corpus/{dialect}/entries       新增语料（body: text, speaker_id, audio_ref?）
- POST /api/v1/dialect-corpus/{dialect}/speakers/grant  登记发音人授权
- POST /api/v1/dialect-corpus/{dialect}/speakers/revoke 撤销授权
- GET  /api/v1/dialect-corpus/{dialect}/offline-lexicon 导出离线兜底词表（仅已授权）
"""
import json
import logging

from aiohttp import web

from fuguoai_core.api.registry import register_routes
from fuguoai_core.guards import api_guard
from fuguoai_core.utils import dialect_corpus as dc
from fuguoai_core.utils.config_holder import get_config

TAG = "dialect_corpus_routes"
logger = logging.getLogger(TAG)


def _dumps(o):
    return json.dumps(o, ensure_ascii=False)


def _add_cors(resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "content-type, authorization"
    return resp


def _ok(data):
    return _add_cors(web.json_response({"ok": True, "data": data}, dumps=_dumps))


def _err(status, message):
    return _add_cors(web.json_response({"code": status, "message": message}, status=status, dumps=_dumps))


async def handle_spec(request):
    user = api_guard(request)
    if isinstance(user, web.Response):
        return _add_cors(user)
    return _ok({"collection_spec": dc.COLLECTION_SPEC,
                "enabled": dc.enabled(get_config() or {})})


async def handle_snapshot(request):
    user = api_guard(request)
    if isinstance(user, web.Response):
        return _add_cors(user)
    dialect = request.match_info["dialect"]
    return _ok(dc.snapshot(get_config() or {}, dialect))


async def handle_entries_get(request):
    user = api_guard(request)
    if isinstance(user, web.Response):
        return _add_cors(user)
    return _ok({"entries": dc.list_entries(request.match_info["dialect"])})


async def _body(request):
    try:
        return await request.json()
    except Exception:
        return {}


async def handle_entries_post(request):
    user = api_guard(request)
    if isinstance(user, web.Response):
        return _add_cors(user)
    cfg = get_config() or {}
    if not dc.enabled(cfg):
        return _err(503, "方言标本库未启用")
    b = await _body(request)
    dialect = request.match_info["dialect"]
    entry = dc.add_entry(cfg, dialect, b.get("text", ""), b.get("speaker_id", ""),
                         b.get("audio_ref", ""))
    if entry is None:
        return _err(400, "登记失败：需已授权发音人且 text 非空")
    return _ok({"entry": entry})


async def handle_speakers_grant(request):
    user = api_guard(request)
    if isinstance(user, web.Response):
        return _add_cors(user)
    cfg = get_config() or {}
    if not dc.enabled(cfg):
        return _err(503, "方言标本库未启用")
    b = await _body(request)
    sid = str(b.get("speaker_id", "")).strip()
    if not sid:
        return _err(400, "speaker_id 必填")
    ok = dc.grant_speaker(cfg, request.match_info["dialect"], sid, b.get("name", ""))
    return _ok({"granted": ok}) if ok else _err(500, "授权登记失败")


async def handle_speakers_revoke(request):
    user = api_guard(request)
    if isinstance(user, web.Response):
        return _add_cors(user)
    cfg = get_config() or {}
    if not dc.enabled(cfg):
        return _err(503, "方言标本库未启用")
    b = await _body(request)
    sid = str(b.get("speaker_id", "")).strip()
    if not sid:
        return _err(400, "speaker_id 必填")
    ok = dc.revoke_speaker(cfg, request.match_info["dialect"], sid)
    return _ok({"revoked": ok}) if ok else _err(404, "发音人不存在")


async def handle_offline_lexicon(request):
    user = api_guard(request)
    if isinstance(user, web.Response):
        return _add_cors(user)
    return _ok(dc.export_offline_lexicon(request.match_info["dialect"]))


async def handle_options(request):
    return _add_cors(web.Response(status=204))


@register_routes
def register(app):
    routes = [
        ("GET", "/api/v1/dialect-corpus/spec", handle_spec),
        ("GET", "/api/v1/dialect-corpus/{dialect}/snapshot", handle_snapshot),
        ("GET", "/api/v1/dialect-corpus/{dialect}/entries", handle_entries_get),
        ("POST", "/api/v1/dialect-corpus/{dialect}/entries", handle_entries_post),
        ("POST", "/api/v1/dialect-corpus/{dialect}/speakers/grant", handle_speakers_grant),
        ("POST", "/api/v1/dialect-corpus/{dialect}/speakers/revoke", handle_speakers_revoke),
        ("GET", "/api/v1/dialect-corpus/{dialect}/offline-lexicon", handle_offline_lexicon),
    ]
    options_paths = set()
    for method, path, handler in routes:
        app.router.add_route(method, path, handler)
        # 同一 path 的 GET/POST 共用资源，OPTIONS 只能注册一次（否则 aiohttp 报重复）
        if path not in options_paths:
            app.router.add_options(path, handle_options)
            options_paths.add(path)
