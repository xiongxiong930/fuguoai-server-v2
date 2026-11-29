"""回忆录产线（11-24 对标 · 方言陪伴交付层）：口述访谈 → 时间轴章节 → 书稿导出。

为什么这是"陪聊硬件唯一能收第二次钱的地方"
--------------------------------------------
对标数据：68% 子女想留长辈故事，真正完成的家庭不足 7%。掌灯人把 AI 回忆录做成
可交付物——对话式访谈顺着时间轴一句一句问，方言重也能识别，口述直出章节，最终
出 PDF/精装实体书。硬件一次性收入之外，内容实体化是唯一可持续的二次付费点。

本模块做什么（纯后端数据层，不调 LLM、不接 ASR）
--------------------------------------------------
  - 口述片段按"人生阶段/年代"归集到时间轴章节（规则：年代关键词 + 显式阶段标注）；
  - 片段 → 章节 → 书稿结构（标题/小节/正文），可加"声音手稿"元数据；
  - 导出 Markdown / 结构化 JSON，预留 PDF 钩子（有 PDF 库时渲染，无则降级 MD）；
  - 默认关（memoir.enabled=false）、原子写、异常吞。

存储：data/memoir/<device_id>.json。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from typing import Any, Dict, List, Optional

_DIRNAME = "memoir"
_WRITE_LOCK = threading.RLock()

# 人生阶段关键词（口述里出现即归入该阶段章节，零 token 规则）
_STAGE_RULES = (
    ("童年", ("小时候", "童年", "上学", "小学", "七八岁", "十来岁")),
    ("青年", ("年轻", "青年", "当兵", "知青", "参加工作", "十几岁", "二十岁")),
    ("成家", ("结婚", "成家", "爱人", "老婆", "老公", "孩子出生", "生了我们")),
    ("中年", ("中年", "下岗", "创业", "买房", "四十岁", "五十岁")),
    ("晚年", ("退休", "晚年", "孙子", "退休后", "这几年", "现在")),
)
# 年代正则：1970s/八十年代/83年/小时候... 抓 4 位年份或"XX年代"
_DECADE_RE = re.compile(r"(19\d{2}|20\d{2})\s*年|([一二三四五六七八九])十年代")


def _get_project_dir() -> str:
    try:
        from fuguoai_config.config_loader import get_project_dir
        return get_project_dir()
    except Exception:
        return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _cfg(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    try:
        return (config or {}).get("memoir", {}) or {}
    except Exception:
        return {}


def enabled(config: Optional[Dict[str, Any]]) -> bool:
    try:
        return bool(_cfg(config).get("enabled", False))
    except Exception:
        return False


def _path(device_id: str) -> str:
    key = hashlib.sha1(str(device_id or "").encode("utf-8")).hexdigest()[:16]
    return os.path.join(_get_project_dir(), "data", _DIRNAME, key + ".json")


def _load(device_id: str) -> Dict[str, Any]:
    p = _path(device_id)
    try:
        if not os.path.exists(p):
            return {"device_id": str(device_id), "fragments": [], "title": ""}
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            doc = json.load(f)
        if not isinstance(doc, dict):
            return {"device_id": str(device_id), "fragments": [], "title": ""}
        doc.setdefault("fragments", [])
        doc.setdefault("title", "")
        return doc
    except Exception:
        return {"device_id": str(device_id), "fragments": [], "title": ""}


def _save(device_id: str, doc: Dict[str, Any]) -> bool:
    try:
        p = _path(device_id)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False)
        os.replace(tmp, p)
        return True
    except Exception:
        return False


def set_title(config, device_id: str, title: str) -> bool:
    if not enabled(config):
        return False
    try:
        with _WRITE_LOCK:
            doc = _load(device_id)
            doc["title"] = str(title or "")[:80]
            return _save(device_id, doc)
    except Exception:
        return False


def add_fragment(config, device_id: str, text: str,
                 stage: str = "", era: str = "", speaker: str = "") -> Optional[Dict[str, Any]]:
    """录入一条口述片段。stage/era 可显式标注；否则从文本规则推断。"""
    if not enabled(config):
        return None
    try:
        text = str(text or "").strip()
        if len(text) < 2:
            return None
        with _WRITE_LOCK:
            doc = _load(device_id)
            inferred_stage = stage or _infer_stage(text)
            inferred_era = era or _infer_era(text)
            fid = hashlib.sha1(f"{device_id}|{text}".encode("utf-8")).hexdigest()[:16]
            frag = {
                "id": fid, "text": text[:2000], "stage": inferred_stage,
                "era": inferred_era, "speaker": str(speaker or "")[:40],
                "ts": int(time.time()),
            }
            existing = next((f for f in doc["fragments"] if f.get("id") == fid), None)
            if existing:
                existing.update(frag)
            else:
                doc["fragments"].append(frag)
            if not _save(device_id, doc):
                return None
            return existing or frag
    except Exception:
        return None


def _infer_stage(text: str) -> str:
    for stage, kws in _STAGE_RULES:
        if any(k in text for k in kws):
            return stage
    return "其他"


def _infer_era(text: str) -> str:
    m = _DECADE_RE.search(text)
    if not m:
        return ""
    if m.group(1):
        return m.group(1) + "年"
    return m.group(2) + "十年代"


def list_fragments(device_id: str) -> List[Dict[str, Any]]:
    try:
        return list(_load(device_id).get("fragments", []))
    except Exception:
        return []


def build_chapters(device_id: str) -> List[Dict[str, Any]]:
    """把片段按人生阶段聚合成章节，阶段内按录入时间排序。"""
    try:
        frags = list_fragments(device_id)
        groups: Dict[str, List[Dict[str, Any]]] = {}
        for f in frags:
            groups.setdefault(f.get("stage") or "其他", []).append(f)
        order = [s for s, _ in _STAGE_RULES] + ["其他"]
        chapters = []
        for stage in order:
            items = groups.get(stage)
            if not items:
                continue
            items.sort(key=lambda x: x.get("ts", 0))
            chapters.append({
                "stage": stage,
                "count": len(items),
                "fragments": items,
            })
        return chapters
    except Exception:
        return []


def export_manuscript(device_id: str, fmt: str = "markdown") -> Dict[str, Any]:
    """导出书稿：Markdown 或结构化 JSON。PDF 钩子预留（无库时降级 markdown）。"""
    try:
        cfg_doc = _load(device_id)
        chapters = build_chapters(device_id)
        title = cfg_doc.get("title") or " memories · 回忆录"
        if fmt == "json":
            return {
                "title": title, "device_id": str(device_id),
                "chapters": chapters, "generated_at": int(time.time()),
            }
        # Markdown 降级（PDF 未装库时的可交付文本稿）
        lines = [f"# {title}", ""]
        for ch in chapters:
            lines += [f"## {ch['stage']}", ""]
            for f in ch["fragments"]:
                era = f"[{f['era']}] " if f.get("era") else ""
                lines += [f"{era}{f['text']}", ""]
        return {
            "title": title, "format": "markdown",
            "content": "\n".join(lines),
            "chapter_count": len(chapters),
            "generated_at": int(time.time()),
        }
    except Exception:
        return {"title": "", "content": "", "chapter_count": 0}


def snapshot(config, device_id: str) -> Dict[str, Any]:
    try:
        frags = list_fragments(device_id)
        chapters = build_chapters(device_id)
        return {
            "enabled": enabled(config),
            "device_id": str(device_id),
            "fragments": len(frags),
            "chapters": len(chapters),
            "title": _load(device_id).get("title", ""),
        }
    except Exception:
        return {"enabled": False, "device_id": str(device_id), "fragments": 0, "chapters": 0}
