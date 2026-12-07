"""家庭记忆擦除审计（卡位C·可核查可擦除链 · 2026-11-29）。

为什么
------
11-26 国家数据局"全过程可追溯"意见稿 + 行业记忆可信性要求：用户删掉的家庭
记忆，必须能回答"删了什么 / 谁删的 / 什么时候 / 来源是什么"。此前
``family_knowledge_routes`` 的 DELETE / DELETE all 只返回 removed，**无任何
持久化记录**——记忆可以无声消失，无法核查。

做什么
------
append-only JSONL：``data/memory_erasure/audit.jsonl``，每条记录：
  - action:        delete（单条） / clear（批量） / cascade_clear（跨模块副本级联擦除）
  - device_id / operator（谁删的，user_id 或 openid）
  - facts:         被删事实的可核查快照（_clean_fact：含 provenance/confidence,
                   source_query, category, ts；不含向量/密钥）
                   cascade_clear 时为各 sidecar 副本的清点（id=副本名，content=条数）
  - count / ts

设计原则
--------
  - **只记不挡**：审计失败绝不影响删除本身（异常全吞，零行为变化）；
  - **零 token**：纯本地文件读写，不调 LLM；
  - **可核查不可篡改**：append-only，不提供任何修改/删除审计的接口；
  - **隐私**：快照只含用户自己的家庭事实，不写 IP / token / 请求体原文。
"""
from __future__ import annotations

import json
import os
import threading
import time
from typing import Any, Dict, List, Optional

_DIRNAME = "memory_erasure"
_AUDIT = "audit.jsonl"
_WRITE_LOCK = threading.Lock()


def _get_project_dir() -> str:
    try:
        from fuguoai_config.config_loader import get_project_dir
        return get_project_dir()
    except Exception:
        return ""


def _audit_path() -> str:
    return os.path.join(_get_project_dir(), "data", _DIRNAME, _AUDIT)


def record_erasure(device_id: str, operator: str, action: str,
                   facts: List[Dict[str, Any]]) -> bool:
    """记一条擦除审计；异常全吞返回 False，绝不阻塞删除主流程。"""
    try:
        if action not in ("delete", "clear", "cascade_clear"):
            return False
        row = {
            "ts": int(time.time()),
            "action": action,
            "device_id": str(device_id or ""),
            "operator": str(operator or "")[:80],
            "count": len(facts),
            # 只保留可核查字段，绝不写向量/密钥；单个快照异常不影响整条
            "facts": [
                {k: f.get(k) for k in (
                    "id", "content", "category", "tags", "ts",
                    "provenance", "confidence", "source_query",
                    "source_turn_id", "revision",
                ) if k in f}
                for f in facts if isinstance(f, dict)
            ],
        }
        p = _audit_path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with _WRITE_LOCK:
            with open(p, "a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        return True
    except Exception:
        return False


def read_audit(device_id: str = "", limit: int = 200) -> List[Dict[str, Any]]:
    """只读最近 N 条擦除审计（新→旧）；异常返回 []。"""
    try:
        p = _audit_path()
        if not os.path.exists(p):
            return []
        rows: List[Dict[str, Any]] = []
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except Exception:
                    continue
                if device_id and ev.get("device_id") != device_id:
                    continue
                rows.append(ev)
        return list(reversed(rows[-limit:]))
    except Exception:
        return []


def audit_summary(device_id: str = "") -> Dict[str, int]:
    """审计汇总：总擦除次数/条数，按 action 分。供 export 与体检消费。"""
    out = {"events": 0, "facts_erased": 0, "delete": 0, "clear": 0,
           "cascade_clear": 0}
    try:
        for ev in read_audit(device_id, limit=100000):
            out["events"] += 1
            a = ev.get("action")
            # cascade_clear 的 count 是 sidecar 副本条数，不是家庭事实数，
            # 不计入 facts_erased，避免导出时把"清了几个副本"误报成"删了几条记忆"。
            if a in ("delete", "clear"):
                out["facts_erased"] += int(ev.get("count", 0) or 0)
                out[a] += 1
            elif a == "cascade_clear":
                out["cascade_clear"] += 1
    except Exception:
        pass
    return out
