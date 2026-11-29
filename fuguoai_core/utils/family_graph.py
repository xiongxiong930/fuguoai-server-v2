"""家庭关系图谱（L1 人级记忆骨架）：person -> fact -> relation。

这是"复果造物工坊"从 device-level memory 升级到 person-level memory 的第一层：
- 当前 family_rag 按 device_id 存事实："这家人发生过什么"；
- 本模块按家庭成员建实体："是谁说的 / 和谁有关 / 哪条事实属于谁"；
- 身份锚点来源可以后接 NFC 角色卡 / 声纹 / 小程序录入，但本骨架不猜身份、不自动合并。

硬约束
------
  - 零 token：纯本地 JSON + 字符串规则，不调 LLM；
  - additive：不改 family_rag 现有文件与 device_id 数据；
  - 保守：只按 external_id / name / alias 精确匹配，不做模糊合并；
  - 可回退：只存引用 fact_id，事实正文仍在 family_rag，可随时重建。
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from typing import Any, Dict, List, Optional

from fuguoai_config.config_loader import get_project_dir

_VERSION = 1


def _norm(s: Any) -> str:
    return "".join(str(s or "").split()).strip().lower()


def _did(device_id: Any) -> str:
    try:
        from fuguoai_core.utils.util import normalize_device_id
        return normalize_device_id(device_id)
    except Exception:
        return _norm(device_id) or "unknown"


class FamilyGraph:
    """按设备隔离的家庭实体/关系/事实引用图。全异常吞掉，绝不阻塞主对话。"""

    def __init__(self, base_dir: Optional[str] = None):
        self._dir = base_dir or os.path.join(get_project_dir(), "data", "family_graph")
        self._lock = threading.RLock()

    # ---- 存储 ----
    def _path(self, device_id: Any) -> str:
        return os.path.join(self._dir, f"{_did(device_id)}.json")

    def _load(self, device_id: Any) -> Dict[str, Any]:
        try:
            with open(self._path(device_id), "r", encoding="utf-8") as f:
                doc = json.load(f)
            if not isinstance(doc, dict):
                raise ValueError("bad graph file")
        except Exception:
            return {"version": _VERSION, "persons": [], "facts": [], "relations": []}
        doc.setdefault("version", _VERSION)
        doc.setdefault("persons", [])
        doc.setdefault("facts", [])
        doc.setdefault("relations", [])
        return doc

    def _save(self, device_id: Any, doc: Dict[str, Any]) -> None:
        try:
            os.makedirs(self._dir, exist_ok=True)
            p = self._path(device_id)
            tmp = p + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(doc, f, ensure_ascii=False, indent=2)
            os.replace(tmp, p)
        except Exception:
            pass

    @staticmethod
    def _clean_person(p: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "id": p.get("id", ""),
            "name": p.get("name", ""),
            "role": p.get("role", ""),
            "aliases": list(p.get("aliases", []) or []),
            "external_id": p.get("external_id", ""),
            "source": p.get("source", ""),
            "created_at": p.get("created_at", 0),
            "last_seen_ts": p.get("last_seen_ts", 0),
        }

    # ---- 实体 ----
    def ensure_person(self, device_id: Any, name: str, role: str = "",
                      aliases: Optional[List[str]] = None, external_id: str = "",
                      source: str = "") -> Dict[str, Any]:
        """精确匹配 external_id 或 name/alias；找不到才新建。绝不模糊合并。"""
        name = str(name or "").strip()
        ext = str(external_id or "").strip()
        now = int(time.time())
        if not name and not ext:
            return {}
        alias_list = [str(a).strip() for a in (aliases or []) if str(a).strip()]
        with self._lock:
            doc = self._load(device_id)
            persons = doc.setdefault("persons", [])
            found = None
            if ext:
                found = next((p for p in persons if str(p.get("external_id", "")).strip() == ext), None)
            if found is None:
                needles = {_norm(name)} | {_norm(a) for a in alias_list}
                needles.discard("")
                for p in persons:
                    candidates = {_norm(p.get("name"))} | {_norm(a) for a in (p.get("aliases") or [])}
                    if candidates & needles:
                        found = p
                        break
            if found is None:
                seed = f"{_did(device_id)}|{ext}|{name}"
                pid = "p_" + hashlib.sha1(seed.encode("utf-8")).hexdigest()[:12]
                found = {
                    "id": pid, "name": name, "role": str(role or "").strip(),
                    "aliases": alias_list, "external_id": ext, "source": str(source or ""),
                    "created_at": now, "last_seen_ts": now,
                }
                persons.append(found)
            else:
                found["last_seen_ts"] = now
                if name and not found.get("name"):
                    found["name"] = name
                if role and not found.get("role"):
                    found["role"] = str(role).strip()
                if ext and not found.get("external_id"):
                    found["external_id"] = ext
                if source and not found.get("source"):
                    found["source"] = str(source)
                merged = list(found.get("aliases", []) or [])
                for a in alias_list:
                    if a not in merged:
                        merged.append(a)
                found["aliases"] = merged[:20]
            self._save(device_id, doc)
            return self._clean_person(found)

    def list_persons(self, device_id: Any) -> List[Dict[str, Any]]:
        try:
            persons = self._load(device_id).get("persons", []) or []
            return [self._clean_person(p) for p in persons]
        except Exception:
            return []

    # ---- 事实引用 ----
    def link_fact(self, device_id: Any, person_id: str, fact_id: str, source: str = "") -> bool:
        person_id = str(person_id or "").strip()
        fact_id = str(fact_id or "").strip()
        if not person_id or not fact_id:
            return False
        with self._lock:
            doc = self._load(device_id)
            if not any(p.get("id") == person_id for p in doc.get("persons", [])):
                return False
            links = doc.setdefault("facts", [])
            hit = next((x for x in links if x.get("fact_id") == fact_id and x.get("person_id") == person_id), None)
            if hit is None:
                links.append({
                    "fact_id": fact_id, "person_id": person_id,
                    "source": str(source or ""), "ts": int(time.time()),
                })
            else:
                hit["ts"] = int(time.time())
                if source and not hit.get("source"):
                    hit["source"] = str(source)
            self._save(device_id, doc)
            return True

    def persons_for_fact(self, device_id: Any, fact_id: str) -> List[str]:
        try:
            fid = str(fact_id or "").strip()
            return [str(x.get("person_id", "")) for x in self._load(device_id).get("facts", [])
                    if x.get("fact_id") == fid and x.get("person_id")]
        except Exception:
            return []

    def facts_for_person(self, device_id: Any, person_id: str) -> List[str]:
        try:
            pid = str(person_id or "").strip()
            return [str(x.get("fact_id", "")) for x in self._load(device_id).get("facts", [])
                    if x.get("person_id") == pid and x.get("fact_id")]
        except Exception:
            return []

    # ---- 关系 ----
    def set_relation(self, device_id: Any, a_id: str, b_id: str,
                     relation: str, source: str = "") -> bool:
        a_id, b_id, relation = str(a_id or ""), str(b_id or ""), str(relation or "").strip()
        if not a_id or not b_id or a_id == b_id or not relation:
            return False
        with self._lock:
            doc = self._load(device_id)
            ids = {p.get("id") for p in doc.get("persons", [])}
            if a_id not in ids or b_id not in ids:
                return False
            x, y = sorted((a_id, b_id))
            rels = doc.setdefault("relations", [])
            hit = next((r for r in rels if r.get("a") == x and r.get("b") == y), None)
            if hit is None:
                rels.append({"a": x, "b": y, "relation": relation[:40],
                             "source": str(source or ""), "ts": int(time.time())})
            else:
                hit["relation"] = relation[:40]
                hit["ts"] = int(time.time())
                if source and not hit.get("source"):
                    hit["source"] = str(source)
            self._save(device_id, doc)
            return True

    def get_graph(self, device_id: Any) -> Dict[str, Any]:
        try:
            doc = self._load(device_id)
            return {
                "device_id": _did(device_id),
                "persons": [self._clean_person(p) for p in doc.get("persons", [])],
                "facts": list(doc.get("facts", []) or []),
                "relations": list(doc.get("relations", []) or []),
            }
        except Exception:
            return {"device_id": _did(device_id), "persons": [], "facts": [], "relations": []}


_instance = None
_instance_lock = threading.Lock()


def get_family_graph(base_dir: Optional[str] = None) -> FamilyGraph:
    global _instance
    if base_dir is not None:
        return FamilyGraph(base_dir)
    if _instance is None:
        with _instance_lock:
            if _instance is None:
                _instance = FamilyGraph()
    return _instance
