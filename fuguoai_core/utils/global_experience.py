"""全局经验聚合层（P4 自进化）：跨设备隐式负反馈 → 只读话术修正建议。

真进化动机
----------
现有自进化要么 per-device（AEC 指纹 / 家庭 RAG / 人格），要么只在预设变体里选
（A/B 晋升），**没有"从大量设备的真实不满里长出全局改进"的能力**。本模块补这一环：

  1. 采集：隐式反馈事件（query + 信号 + 分数 + 设备 + 桶）在后台单线程追加到
     ``data/global_experience/events.jsonl``；
  2. 聚合：离线读 JSONL，按归一化 query 聚类，筛出"高频 + 高负面率"的问题，
     产出**只读建议** ``data/global_experience/suggestions_<ts>.json``。

为什么必须先采集
----------------
此前隐式反馈只上报内存 METRICS + 喂 A/B 引擎，**明细用完即弃**——即使跑几个月也
无法回溯"用户到底在哪些问题上不满"。采集是刚需；聚合先做最小可用版。

硬约束
------
  - **零 token**：纯本地统计，不调 LLM；
  - **零延迟**：采集只在隐式反馈的后台线程 ``_consume`` 里做；聚合是离线 CLI，
    都不占对话线程；
  - **只读建议**：产物带 ``status=proposed`` / ``auto_applied=false``，绝不改
    config / prompt / 变体 / 知识库；采纳与否是人工决定；
  - **隐私**：默认存归一化截断文本（60 字）；``store_query=false`` 则只存信号统计；
    全部本地落盘、不联网；
  - **默认关闭**（守先别固）：``global_experience.enabled=false`` 时不采集；
  - 全部异常吞掉，绝不阻塞主流程。

用法
----
  # 采集：由 implicit_feedback._consume 自动调用（enabled 时），无需手动
  # 聚合（离线，可低频 cron）：
  python -m fuguoai_core.utils.global_experience
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections import defaultdict
from typing import Any, Dict, List, Optional

_DIRNAME = "global_experience"
_EVENTS = "events.jsonl"
_NEG_SIGNALS = ("bargein", "repeat", "negation")

_write_lock = threading.Lock()


def _get_project_dir() -> str:
    """惰性取项目根：避免导入期拉起 config 重链路（与 ab_promotion 同范式）。"""
    try:
        from fuguoai_config.config_loader import get_project_dir
        return get_project_dir()
    except Exception:
        return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _cfg(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    try:
        return (config or {}).get("global_experience", {}) or {}
    except Exception:
        return {}


def enabled(config: Optional[Dict[str, Any]]) -> bool:
    try:
        return bool(_cfg(config).get("enabled", False))
    except Exception:
        return False


def _dir(config: Optional[Dict[str, Any]] = None) -> str:
    name = _cfg(config).get("dir") or _DIRNAME
    d = os.path.join(_get_project_dir(), "data", str(name))
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        pass
    return d


def _events_path(config: Optional[Dict[str, Any]] = None) -> str:
    return os.path.join(_dir(config), _EVENTS)


def _norm(text: Optional[str], max_chars: int) -> str:
    """归一化：去空白、转小写、截断。用于聚类与隐私脱敏。"""
    if not text:
        return ""
    t = "".join(ch for ch in str(text).strip().lower() if not ch.isspace())
    return t[:max_chars]


def _rotate_if_needed(path: str, max_bytes: int) -> None:
    """单文件超阈值则轮转为 events.1.jsonl（覆盖更旧的），防无限增长。"""
    try:
        if max_bytes <= 0 or not os.path.exists(path):
            return
        if os.path.getsize(path) >= max_bytes:
            bak = path + ".1"
            if os.path.exists(bak):
                os.remove(bak)
            os.replace(path, bak)
    except Exception:
        pass


def collect(config, dev: str, bucket: str, query: Optional[str],
            signals: List[str], score: float) -> bool:
    """采集一条隐式反馈事件（由隐式反馈后台线程调用）。绝不抛异常。

    受 ``global_experience.enabled`` 门控；``collect=false`` 可单独停采集。
    返回是否成功写入。
    """
    try:
        cfg = _cfg(config)
        if not bool(cfg.get("enabled", False)):
            return False
        if not bool(cfg.get("collect", True)):
            return False
        max_chars = int(cfg.get("query_max_chars", 60) or 60)
        store_q = bool(cfg.get("store_query", True))
        q = _norm(query, max_chars) if store_q else ""
        rec = {
            "ts": int(time.time()),
            "dev": str(dev or ""),
            "bucket": str(bucket or "A"),
            "q": q,
            "signals": [str(s) for s in (signals or [])],
            "score": round(float(score), 3),
        }
        path = _events_path(config)
        max_bytes = int(cfg.get("max_bytes", 5 * 1024 * 1024) or 0)
        line = json.dumps(rec, ensure_ascii=False) + "\n"
        with _write_lock:
            _rotate_if_needed(path, max_bytes)
            with open(path, "a", encoding="utf-8") as f:
                f.write(line)
        return True
    except Exception:
        return False


def _iter_events(config):
    """逐行读事件 JSONL，跳过坏行。"""
    path = _events_path(config)
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if isinstance(rec, dict):
                    yield rec
    except Exception:
        return


def aggregate(config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """离线聚合：产出只读话术修正建议。绝不改 config / prompt / 变体。

    返回摘要 dict；产物写 ``data/global_experience/suggestions_<ts>.json``。
    筛选门槛：出现次数 >= min_occurrences、负面率 >= neg_rate_floor、
    涉及设备数 >= min_devices（防单设备噪声冒充"全局经验"）。
    """
    cfg = _cfg(config)
    min_occ = int(cfg.get("min_occurrences", 5) or 5)
    min_dev = int(cfg.get("min_devices", 2) or 2)
    neg_floor = float(cfg.get("neg_rate_floor", 0.4) or 0.4)
    top_k = int(cfg.get("top_k", 10) or 10)

    total = 0
    neg_total = 0
    by_q = defaultdict(lambda: {"n": 0, "neg": 0, "score_sum": 0.0, "devs": set()})
    ts_min, ts_max = None, None
    for rec in _iter_events(config):
        total += 1
        sig = [str(s) for s in (rec.get("signals") or [])]
        is_neg = any(s in _NEG_SIGNALS for s in sig)
        if is_neg:
            neg_total += 1
        q = str(rec.get("q") or "") or "(未存储文本)"
        g = by_q[q]
        g["n"] += 1
        g["neg"] += 1 if is_neg else 0
        try:
            g["score_sum"] += float(rec.get("score", 0) or 0)
        except Exception:
            pass
        try:
            g["devs"].add(str(rec.get("dev") or ""))
        except Exception:
            pass
        try:
            ts = int(rec.get("ts", 0) or 0)
            if ts:
                ts_min = ts if ts_min is None else min(ts_min, ts)
                ts_max = ts if ts_max is None else max(ts_max, ts)
        except Exception:
            pass

    candidates = []
    for q, g in by_q.items():
        neg_rate = g["neg"] / g["n"] if g["n"] else 0.0
        if g["n"] < min_occ or neg_rate < neg_floor or len(g["devs"]) < min_dev:
            continue
        candidates.append({
            "query": q,
            "occurrences": g["n"],
            "neg_count": g["neg"],
            "neg_rate": round(neg_rate, 4),
            "devices": len(g["devs"]),
            "avg_score": round(g["score_sum"] / g["n"], 3) if g["n"] else 0.0,
        })
    # 先按负面率、再按出现次数排序（高频且高负面优先）
    candidates.sort(key=lambda x: (x["neg_rate"], x["occurrences"]), reverse=True)
    suggestions = candidates[:top_k]
    for s in suggestions:
        s["suggestion"] = (
            "高频负面问题：建议人工复核该问法对应的话术 / 知识覆盖 / 音色长度；"
            "本建议仅供参考，不会自动生效。"
        )

    report = {
        "status": "proposed",
        "auto_applied": False,
        "generated_at": int(time.time()),
        "window": {
            "total_events": total,
            "neg_events": neg_total,
            "overall_neg_rate": round(neg_total / total, 4) if total else 0.0,
            "devices": len({str(r.get("dev") or "") for r in _iter_events(config)}),
            "ts_min": ts_min,
            "ts_max": ts_max,
        },
        "criteria": {
            "min_occurrences": min_occ,
            "min_devices": min_dev,
            "neg_rate_floor": neg_floor,
            "top_k": top_k,
        },
        "suggestions": suggestions,
    }

    # 只读建议落盘（best-effort，绝不因写失败抛异常）
    path = os.path.join(_dir(config), f"suggestions_{report['generated_at']}.json")
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
    except Exception:
        path = None

    try:
        from fuguoai_core.utils.metrics import METRICS
        METRICS.set_gauge(
            "fuguoai_global_experience_suggestions",
            len(suggestions),
            labels={},
            help_text="全局经验聚合：本轮产出的只读话术修正建议数",
        )
    except Exception:
        pass

    return {"summary": report["window"], "suggestion_count": len(suggestions),
            "path": path, "suggestions": suggestions}


def _load_config() -> Dict[str, Any]:
    """CLI 用：优先合并真值（config.yaml ⊕ data/.config.yaml）。"""
    merged: Dict[str, Any] = {}
    try:
        from fuguoai_config.config_loader import get_config
        return get_config() or {}
    except Exception:
        pass
    base = _get_project_dir()
    for p in (os.path.join(base, "config.yaml"),
              os.path.join(base, "data", ".config.yaml")):
        if not os.path.exists(p):
            continue
        try:
            import yaml
            d = yaml.safe_load(open(p, encoding="utf-8")) or {}
            for k, v in d.items():
                if isinstance(v, dict) and isinstance(merged.get(k), dict):
                    merged[k].update(v)
                else:
                    merged[k] = v
        except Exception:
            pass
    return merged


if __name__ == "__main__":
    try:
        result = aggregate(_load_config())
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except Exception as e:
        print(json.dumps({"error": str(e)}, ensure_ascii=False))
