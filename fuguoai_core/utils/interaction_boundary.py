"""交互边界状态层：暂停主动 / 关系终止（11-30 指引 5.1，零 token，用户权利不可被后台开关挡住）。

为什么独立成层
--------------
对标 2026-12-02 P1：11-30《拟人化互动服务管理暂行办法》指引要求"评估情感依恋/关系依赖/
退出困难风险，设置交互退出与关系终止机制，不得以延长使用时长或增强情感依恋作为优化目标"。
我方后端此前无 pause/terminate 端点，小程序只有"退出登录"。

与"删除"的区别（重要）
----------------------
- 删除（DELETE /all + 级联擦除）：物理清数据，不可恢复；
- 关系终止（本模块）：**不删任何数据**，只做两件事——① 停系统主动打扰；
  ② 家庭记忆置 inactive（不进 prompt 注入）。用户显式 restore 可原样恢复。
  这是"退出权利"，不是"封号"——用户主动开口仍正常对话。

语义
----
- status=active      ：正常（无状态文件即 active，零行为变化）
- status=paused      ：停系统主动推导；可带时长自动恢复；用户开口不受限
- status=terminated  ：停系统主动 + 记忆软挂起；**必须显式 restore**（不自动到期）

所有读写 fail-soft：异常一律按 active 处理、绝不抛给调用方；写用临时文件+replace。
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from typing import Any, Dict, Optional

_DIRNAME = "interaction_boundary"
_STATE = "state.json"
MAX_PAUSE_SECONDS = 30 * 86400          # 暂停上限 30 天，防误设超长
_KEEP_EVENTS = 20
_LOCK = threading.Lock()


def _get_project_dir() -> str:
    try:
        from fuguoai_config.config_loader import get_project_dir
        return get_project_dir()
    except Exception:
        return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _path(device_id: str) -> str:
    safe = str(device_id or "").replace(":", "_").replace("/", "_")
    return os.path.join(_get_project_dir(), "data", _DIRNAME, safe, _STATE)


def _active(did: str) -> Dict[str, Any]:
    return {"device_id": did, "status": "active", "paused_until": 0,
            "reason": "", "operator": "", "ts": 0, "updated_at": 0,
            "resume_requires_explicit": False, "events": []}


def _read(device_id: str) -> Dict[str, Any]:
    did = str(device_id or "")
    p = _path(did)
    try:
        if not os.path.exists(p):
            return _active(did)
        with open(p, "r", encoding="utf-8") as f:
            doc = json.load(f)
        if not isinstance(doc, dict) or doc.get("status") not in ("active", "paused", "terminated"):
            return _active(did)
        # 补齐旧文件缺字段，避免调用方 KeyError
        base = _active(did)
        base.update(doc)
        if not isinstance(base.get("events"), list):
            base["events"] = []
        return base
    except Exception:
        return _active(did)


def _write(state: Dict[str, Any]) -> bool:
    p = _path(state.get("device_id", ""))
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(p), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(state, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, p)
            return True
        except Exception:
            try:
                os.unlink(tmp)
            except Exception:
                pass
            return False
    except Exception:
        return False


def _mutate(device_id: str, **changes) -> Dict[str, Any]:
    did = str(device_id or "")
    with _LOCK:
        state = _read(did)
        ev = {
            "ts": int(time.time()),
            "from": state.get("status", "active"),
            "to": changes.get("status", state.get("status", "active")),
            "action": changes.pop("__action", ""),
            "reason": changes.get("reason", ""),
            "operator": changes.get("operator", ""),
        }
        state.update(changes)
        state["device_id"] = did
        state["updated_at"] = int(time.time())
        events = list(state.get("events") or [])
        events.append(ev)
        state["events"] = events[-_KEEP_EVENTS:]
        if not _write(state):
            return _read(did)  # 写失败：返回磁盘真值，绝不谎报生效
        return dict(state)


def get_state(device_id: str) -> Dict[str, Any]:
    """只读完整状态（含最近事件），供 status 端点/导出用。"""
    return _read(device_id)


def is_quiet(device_id: str, now: Optional[int] = None) -> bool:
    """系统是否应停止主动打扰。paused 到期自动恢复；terminated 不自动恢复。

    默认 active：无状态文件 / 坏文件 / 任何异常都返回 False（零行为变化）。
    """
    try:
        state = _read(device_id)
        status = state.get("status")
        if status == "terminated":
            return True
        if status == "paused":
            until = int(state.get("paused_until") or 0)
            if until == 0:
                return True
            return int(now or time.time()) < until
        return False
    except Exception:
        return False


def pause(device_id: str, operator: str = "", duration_seconds: int = 0,
          reason: str = "user_request") -> Optional[Dict[str, Any]]:
    """暂停系统主动。duration_seconds<=0 表示无限期（直到显式 resume）。

    超出 MAX_PAUSE_SECONDS 返回 None（调用方应回 400），不静默截断。
    """
    try:
        d = int(duration_seconds or 0)
    except Exception:
        return None
    if d < 0 or d > MAX_PAUSE_SECONDS:
        return None
    until = int(time.time()) + d if d > 0 else 0
    return _mutate(device_id, status="paused", paused_until=until,
                   reason=str(reason)[:80], operator=str(operator)[:80],
                   resume_requires_explicit=False, __action="pause")


def resume(device_id: str, operator: str = "", reason: str = "user_resume") -> Dict[str, Any]:
    """恢复系统主动（仅解除暂停，不解关系终止）。"""
    return _mutate(device_id, status="active", paused_until=0,
                   reason=str(reason)[:80], operator=str(operator)[:80],
                   resume_requires_explicit=False, __action="resume")


def terminate(device_id: str, operator: str = "",
              reason: str = "relationship_termination") -> Dict[str, Any]:
    """关系终止：停主动 + 软挂起家庭记忆（不删、可恢复）。

    编排：先挂起记忆（失败不阻断状态落地），再写 terminated 状态。
    返回 state，其中 suspended_facts 记本次挂起条数，供响应核查。
    """
    did = str(device_id or "")
    suspended = 0
    try:
        from fuguoai_core.utils.family_rag import get_family_rag
        store = get_family_rag()
        if store is not None:
            suspended = int(store.suspend_all(did, operator) or 0)
    except Exception:
        suspended = 0
    state = _mutate(did, status="terminated", paused_until=0,
                    reason=str(reason)[:80], operator=str(operator)[:80],
                    resume_requires_explicit=True, __action="terminate")
    state["suspended_facts"] = suspended
    return state


def restore(device_id: str, operator: str = "") -> Dict[str, Any]:
    """显式恢复关系：还原被挂起的家庭记忆 + 解除终止。

    只还原带 suspend_reason=relationship_termination 的条目；本来 active=False
    的纠错候选/被软淘汰对端不被动。恢复失败不阻断状态落地，条数随响应返回。
    """
    did = str(device_id or "")
    restored = 0
    try:
        from fuguoai_core.utils.family_rag import get_family_rag
        store = get_family_rag()
        if store is not None:
            restored = int(store.restore_all(did, operator) or 0)
    except Exception:
        restored = 0
    state = _mutate(did, status="active", paused_until=0,
                    reason="user_restore", operator=str(operator)[:80],
                    resume_requires_explicit=False, __action="restore")
    state["restored_facts"] = restored
    return state


def status(device_id: str, now: Optional[int] = None) -> Dict[str, Any]:
    """对外展示的状态摘要（不含内部事件明细）。"""
    state = _read(device_id)
    until = int(state.get("paused_until") or 0)
    return {
        "device_id": state.get("device_id", str(device_id or "")),
        "status": state.get("status", "active"),
        "quiet": is_quiet(device_id, now),
        "paused_until": until,
        "remaining_seconds": max(0, until - int(now or time.time())) if until else 0,
        "resume_requires_explicit": bool(state.get("resume_requires_explicit")),
        "reason": state.get("reason", ""),
        "updated_at": int(state.get("updated_at") or 0),
    }
