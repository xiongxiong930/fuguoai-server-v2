"""把 BrandKB 已发布文档转换成小程序内容页可展示的 JSON 项。

设计约束：
- 真源仍是 BrandKB published 文档，不另建一套内容库；
- 内部话术条目（回答边界/口径提示/检索别名）不进小程序；
- 输出结构与小程序本地 data/content.js 一致：id/category/title/summary/paragraphs/tags；
- 纯函数，无网络/文件 IO，便于回归测试。
"""
import re

# 这些是给 AI 看的边界/检索规则，不展示给居民。
_HIDE_TITLE_PATTERNS = (
    "回答边界",
    "口径差异",
    "回答前先看",
    "周边游但不属于",
    "辖区资源概览",
)

# BrandKB doc 不保存 build_content.py 的 slug，按现有标签还原本地 5 条 story 分类。
_STORY_TAGS = (
    "地名由来", "OPC",
    "街道身份", "基本概况",
    "中央单位", "驻区资源",
    "学校", "驻京机构",
)


def should_hide(doc: dict) -> bool:
    title = str((doc or {}).get("title") or "")
    return any(p in title for p in _HIDE_TITLE_PATTERNS)


def display_text(text) -> str:
    """面向终端用户展示时，去掉给 AI 看的边界提示括注。"""
    s = str(text or "")
    s = re.sub(r"（公开资料(?:[^）]*)）", "", s)
    s = re.sub(r"（注：[^）]*资料口径[^）]*）", "", s)
    s = re.sub(r"（注：[^）]*口径[^）]*）", "", s)
    s = re.sub(r"甲方[^。]*?互相印证。", "", s)
    return s.strip()


def display_paragraphs(text) -> list:
    """详情页分段：按句末标点切成短段，避免一大坨长文。"""
    parts = re.split(r"(?<=[。！？!?])", str(text or ""))
    paras, buf = [], ""
    for p in parts:
        if not p:
            continue
        buf += p
        if (buf.count("。") >= 2 or buf.count("！") >= 2
                or buf.count("？") >= 2 or len(buf) >= 80):
            paras.append(buf.strip())
            buf = ""
    if buf.strip():
        paras.append(buf.strip())
    return paras or [str(text or "")]


def _to_story(doc: dict) -> bool:
    tags = [str(t) for t in (doc.get("tags") or [])]
    return any(t in _STORY_TAGS for t in tags)


def build_items(docs) -> list:
    """BrandKB docs → 小程序内容页 items（保留输入顺序）。"""
    out = []
    for d in docs or []:
        if not isinstance(d, dict) or should_hide(d):
            continue
        title = display_text(d.get("title"))
        text = display_text(d.get("text"))
        if not title or not text:
            continue
        summary = text.split("。", 1)[0].strip() + ("。" if "。" in text else "")
        if len(summary) > 90:
            summary = summary[:88] + "…"
        tags = [str(t).strip() for t in (d.get("tags") or []) if str(t).strip() != "公开资料"]
        out.append({
            "id": str(d.get("id") or ""),
            "category": "story" if _to_story(d) else "encyclopedia",
            "title": title,
            "summary": summary,
            "paragraphs": display_paragraphs(text),
            "tags": tags,
            "kbCategory": str(d.get("category") or ""),
        })
    return out
