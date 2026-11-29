"""文创/潮玩交付层 API（/api/v1/craft）：纹样确权 + 动作纠错 + 双机配对。

用户态守卫 api_guard；默认关（写接口 503，读接口返空/快照）。

纹样确权：
- GET  /api/v1/craft/patterns                  列出纹样 (?kind=original|generated)
- GET  /api/v1/craft/patterns/{id}/certificate 确权清单（血缘链）
- POST /api/v1/craft/patterns/original         登记原纹样
- POST /api/v1/craft/patterns/generated        登记生成物（含 parent_id/reference_ids）
动作纠错：
- GET  /api/v1/craft/motion/{action_id}        模板快照
- POST /api/v1/craft/motion/{action_id}/template 注册模板
- POST /api/v1/craft/motion/{action_id}/compare 实时比对
双机配对：
- POST /api/v1/craft/pairing/session           发起会话
- POST /api/v1/craft/pairing/{sid}/touch       相触确认解锁
- GET  /api/v1/craft/pairing/unlocked          已解锁剧情 (?device_id=)
"""
import json
import logging

from aiohttp import web

from fuguoai_core.api.registry import register_routes
from fuguoai_core.guards import api_guard
from fuguoai_core.utils import pattern_provenance as pp
from fuguoai_core.utils import motion_correction as mc
from fuguoai_core.utils import device_pairing as dp
from fuguoai_core.utils.config_holder import get_config

TAG = "craft_routes"
logger = logging.getLogger(TAG)


def _dumps(o):
    return json.dumps(o, ensure_ascii=False)


def _cors(resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "content-type, authorization"
    return resp


def _ok(data):
    return _cors(web.json_response({"ok": True, "data": data}, dumps=_dumps))


def _err(status, message):
    return _cors(web.json_response({"code": status, "message": message}, status=status, dumps=_dumps))


def _guard(request):
    u = api_guard(request)
    return _cors(u) if isinstance(u, web.Response) else None


async def _body(request):
    try:
        return await request.json()
    except Exception:
        return {}


# ---- 纹样确权 ----
async def handle_patterns_list(request):
    if e := _guard(request):
        return e
    return _ok({"patterns": pp.list_patterns(request.query.get("kind", ""))})


async def handle_pattern_certificate(request):
    if e := _guard(request):
        return e
    return _ok(pp.export_certificate(request.match_info["pid"]))


async def handle_pattern_original(request):
    if e := _guard(request):
        return e
    cfg = get_config() or {}
    if not pp.enabled(cfg):
        return _err(503, "纹样确权链未启用")
    b = await _body(request)
    rec = pp.register_original(cfg, b.get("content", ""), b.get("inheritor", ""),
                               b.get("origin", ""), b.get("license", "owned"))
    return _ok({"pattern": rec}) if rec else _err(400, "登记失败")


async def handle_pattern_generated(request):
    if e := _guard(request):
        return e
    cfg = get_config() or {}
    if not pp.enabled(cfg):
        return _err(503, "纹样确权链未启用")
    b = await _body(request)
    rec = pp.register_generated(cfg, b.get("content", ""), b.get("parent_id", ""),
                                b.get("reference_ids"))
    return _ok({"pattern": rec}) if rec else _err(400, "生成物登记失败：来源未授权或未登记")


# ---- 动作纠错 ----
async def handle_motion_snapshot(request):
    if e := _guard(request):
        return e
    return _ok(mc.snapshot(get_config() or {}, request.match_info["action_id"]))


async def handle_motion_template(request):
    if e := _guard(request):
        return e
    cfg = get_config() or {}
    if not mc.enabled(cfg):
        return _err(503, "动作纠错未启用")
    b = await _body(request)
    rec = mc.register_template(cfg, request.match_info["action_id"], b.get("name", ""),
                               b.get("keypoints", []), float(b.get("tolerance", 0.08)),
                               b.get("joint_names"))
    return _ok({"template": rec}) if rec else _err(400, "模板注册失败：keypoints 非法")


async def handle_motion_compare(request):
    if e := _guard(request):
        return e
    cfg = get_config() or {}
    if not mc.enabled(cfg):
        return _err(503, "动作纠错未启用")
    b = await _body(request)
    return _ok(mc.compare(cfg, request.match_info["action_id"],
                          b.get("keypoints", []), float(b.get("tolerance", 0))))


# ---- 双机配对 ----
async def handle_pairing_session(request):
    if e := _guard(request):
        return e
    cfg = get_config() or {}
    if not dp.enabled(cfg):
        return _err(503, "双机配对未启用")
    b = await _body(request)
    s = dp.start_session(cfg, b.get("device_a", ""), b.get("device_b", ""), b.get("nonce", ""))
    return _ok({"session": s}) if s else _err(400, "会话创建失败：设备 ID 非法或相同")


async def handle_pairing_touch(request):
    if e := _guard(request):
        return e
    cfg = get_config() or {}
    if not dp.enabled(cfg):
        return _err(503, "双机配对未启用")
    b = await _body(request)
    r = dp.confirm_touch(cfg, request.match_info["sid"], b.get("nonce", ""), b.get("story_key", ""))
    return _ok({"unlock": r}) if r else _err(400, "相触校验失败：nonce 错误/会话过期")


async def handle_pairing_unlocked(request):
    if e := _guard(request):
        return e
    return _ok({"unlocked": dp.list_unlocked(request.query.get("device_id", ""))})


async def handle_options(request):
    return _cors(web.Response(status=204))


@register_routes
def register(app):
    routes = [
        ("GET", "/api/v1/craft/patterns", handle_patterns_list),
        ("GET", "/api/v1/craft/patterns/{pid}/certificate", handle_pattern_certificate),
        ("POST", "/api/v1/craft/patterns/original", handle_pattern_original),
        ("POST", "/api/v1/craft/patterns/generated", handle_pattern_generated),
        ("GET", "/api/v1/craft/motion/{action_id}", handle_motion_snapshot),
        ("POST", "/api/v1/craft/motion/{action_id}/template", handle_motion_template),
        ("POST", "/api/v1/craft/motion/{action_id}/compare", handle_motion_compare),
        ("POST", "/api/v1/craft/pairing/session", handle_pairing_session),
        ("POST", "/api/v1/craft/pairing/{sid}/touch", handle_pairing_touch),
        ("GET", "/api/v1/craft/pairing/unlocked", handle_pairing_unlocked),
    ]
    done = set()
    for method, path, handler in routes:
        app.router.add_route(method, path, handler)
        if path not in done:
            app.router.add_options(path, handle_options)
            done.add(path)
