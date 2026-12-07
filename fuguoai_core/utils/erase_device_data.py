"""跨模块擦除半径：用户删除记忆时，同步清理后台各模块的该设备数据副本。

合规依据（对标 2026-12-04）：7-15 已施行《拟人化互动服务管理暂行办法》
解读明确"删除后后台长期记忆和数据副本也应同步清理"。回源活代码发现：
``family_knowledge_routes.handle_clear`` 只清 FamilyRAG 一表 + 记审计，
以下 sidecar 的该设备副本不级联：
  - data/global_experience/events.jsonl    （dev 字段）
  - data/action_memory/events.jsonl        （device_id 字段）
  - data/ability_erosion/protected.json    （device_id 字段，按 fact_id 键）
  - data/ability_erosion/audit.jsonl       （device_id 字段）

设计约束（零 token、fail-soft、保守）：
  * 只删本设备记录，逐行过滤后重写，其他设备数据原样保留；
  * 原子写（临时文件 + os.replace），写坏时保留原文件；
  * 每个副本删除结果写擦除审计（复用 memory_erasure_audit），可核查；
  * 不碰全局聚合产物（suggestions_*.json：多设备混合，按单设备删会毁数据）；
  * 不碰 mem_local_short 的 .memory.yaml（多设备共用一文件、按 role_id 键，
    单设备清理风险高，单独评估）；
  * 异常全吞、返回统计，绝不因为某个副本失败阻断主删除流程。
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
from typing import Any, Dict, List, Optional

_WRITE_LOCK = threading.Lock()


def _get_project_dir() -> str:
    try:
        from fuguoai_config.config_loader import get_project_dir
        return get_project_dir()
    except Exception:
        return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _data_path(*parts: str) -> str:
    return os.path.join(_get_project_dir(), "data", *parts)


def _atomic_write_text(path: str, text: str) -> bool:
    """原子重写文本文件：先写临时文件再 replace，失败保留原文件。"""
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
            return True
        except Exception:
            try:
                os.unlink(tmp)
            except Exception:
                pass
            return False
    except Exception:
        return False


def _atomic_write_lines(path: str, lines: List[str]) -> bool:
    """原子重写 JSONL：先写临时文件再 replace，失败保留原文件。"""
    text = "".join(line if line.endswith("\n") else line + "\n" for line in lines)
    return _atomic_write_text(path, text)


def _erase_jsonl(path: str, device_id: str, field: str) -> int:
    """过滤掉字段等于 device_id 的行；返回删除条数。失败返回 -1。"""
    try:
        if not os.path.exists(path):
            return 0
        with open(path, "r", encoding="utf-8") as f:
            raw = f.readlines()
        kept: List[str] = []
        removed = 0
        for line in raw:
            try:
                row = json.loads(line)
                if str(row.get(field, "")) == device_id:
                    removed += 1
                    continue
            except Exception:
                kept.append(line)  # 坏行不动，交原逻辑处理
                continue
            kept.append(line)
        if removed == 0:
            return 0
        return removed if _atomic_write_lines(path, kept) else -1
    except Exception:
        return -1


def _erase_protected(path: str, device_id: str) -> int:
    """protected.json 是 {fact_id: rec} dict，按 rec.device_id 删条目。"""
    try:
        if not os.path.exists(path):
            return 0
        with open(path, "r", encoding="utf-8") as f:
            doc = json.load(f)
        if not isinstance(doc, dict):
            return 0
        victims = [k for k, v in doc.items()
                   if isinstance(v, dict) and str(v.get("device_id", "")) == device_id]
        if not victims:
            return 0
        for k in victims:
            doc.pop(k, None)
        # 复用原子写：写坏时保留原 protected.json，不留半截 JSON
        text = json.dumps(doc, ensure_ascii=False, indent=2)
        return len(victims) if _atomic_write_text(path, text) else -1
    except Exception:
        return -1


def erase_device_data(device_id: str, operator: str = "user",
                      action: str = "clear") -> Dict[str, Any]:
    """级联清理本设备在后台 sidecar 的数据副本。

    Args:
        device_id: 归一化的设备 id（与写入侧一致）
        operator: 操作者（写审计用）
        action: 触发动作（delete/clear，写审计用）

    Returns:
        {"device_id":..., "results": {副本名: 删除条数或 -1=失败},
         "total": 成功删除总数, "errors": 失败副本列表}
    """
    out: Dict[str, Any] = {
        "device_id": device_id, "results": {}, "total": 0, "errors": []
    }
    if not device_id:
        out["errors"].append("empty_device_id")
        return out

    jobs = (
        ("global_experience_events", _data_path("global_experience", "events.jsonl"), "dev", _erase_jsonl),
        ("action_memory_events", _data_path("action_memory", "events.jsonl"), "device_id", _erase_jsonl),
        ("ability_erosion_audit", _data_path("ability_erosion", "audit.jsonl"), "device_id", _erase_jsonl),
    )
    with _WRITE_LOCK:
        for name, path, field, fn in jobs:
            try:
                n = fn(path, device_id, field)
            except Exception:
                n = -1
            out["results"][name] = n
            if n > 0:
                out["total"] += n
            elif n < 0:
                out["errors"].append(name)

        n = _erase_protected(_data_path("ability_erosion", "protected.json"), device_id)
        out["results"]["ability_erosion_protected"] = n
        if n > 0:
            out["total"] += n
        elif n < 0:
            out["errors"].append("ability_erosion_protected")

    # 审计：每个副本的处理结果都留痕（失败也留痕，便于核查"删干净了吗"）。
    # record_erasure 只保留白名单字段（id/content/category/...），故把副本名与
    # 条数塞进 id/content；action 固定 cascade_clear=设备级整批副本清理。
    try:
        from fuguoai_core.utils.memory_erasure_audit import record_erasure
        cascade_facts = [
            {"id": k, "content": f"removed={v}",
             "category": f"cascade_{action}"}
            for k, v in out["results"].items()
        ]
        record_erasure(device_id, operator, "cascade_clear", cascade_facts)
    except Exception:
        pass
    return out


def snapshot(device_id: str = "") -> Dict[str, Any]:
    """只读快照：各 sidecar 中该设备的残留条数（验收/体检用）。"""
    out: Dict[str, Any] = {"device_id": device_id, "counts": {}}
    probes = (
        ("global_experience_events", _data_path("global_experience", "events.jsonl"), "dev"),
        ("action_memory_events", _data_path("action_memory", "events.jsonl"), "device_id"),
        ("ability_erosion_audit", _data_path("ability_erosion", "audit.jsonl"), "device_id"),
    )
    for name, path, field in probes:
        cnt = 0
        try:
            if os.path.exists(path):
                with open(path, "r", encoding="utf-8") as f:
                    for line in f:
                        try:
                            if str(json.loads(line).get(field, "")) == device_id:
                                cnt += 1
                        except Exception:
                            pass
        except Exception:
            cnt = -1
        out["counts"][name] = cnt
    try:
        p = _data_path("ability_erosion", "protected.json")
        if os.path.exists(p):
            with open(p, "r", encoding="utf-8") as f:
                doc = json.load(f)
            out["counts"]["ability_erosion_protected"] = sum(
                1 for v in (doc.values() if isinstance(doc, dict) else [])
                if isinstance(v, dict) and str(v.get("device_id", "")) == device_id
            )
    except Exception:
        out["counts"]["ability_erosion_protected"] = -1
    return out
