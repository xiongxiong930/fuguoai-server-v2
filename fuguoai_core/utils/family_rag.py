"""家庭 RAG 知识库（创新维度⑤）。

真进化动机：复果AI 此前只有"对话摘要"记忆（mem_local_short / MemoryRAG），
没有"家庭客观事实"这一层。用户说"我家猫叫咪咪""爸爸对花粉过敏"，这些事实
散落在对话里无法结构化召回。本模块让设备"记住家里的事"并在相关对话语义注入：

  - 对话自动抽取（三段式后台 LLM，零手动录入）：每轮首层对话后抽取家庭事实；
  - 可插拔 embedding：LocalHashEmbedding（零依赖降级）/ OpenAIEmbedding（远程真语义）/ LocalSTEmbedding（本地 sentence-transformers 真语义，离线隐私）；
  - 向量检索 top-k 注入 <family_knowledge> 块，独立于记忆通道；
  - 相关度闸门（min_score / rel_gap，默认 0 = 关闭）：挡住"无关问句也把家庭事实塞进 prompt"的噪声注入；
  - 全异常吞掉，绝不阻塞主对话；存储原子写，维度不匹配安全跳过。

与维度②(persona)、维度④(dialogue_eval) 同范式：专用线程池 + 超时熔断 + 单例。
"""

import asyncio
import copy
import hashlib
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np

from fuguoai_config.config_loader import get_project_dir
from fuguoai_config.logger import setup_logging
from fuguoai_core.providers.embedding import create_embedding_instance
from fuguoai_core.utils.llm import create_instance
from fuguoai_core.utils.metrics import METRICS
from fuguoai_core.utils.util import normalize_device_id

TAG = __name__
logger = setup_logging()

_CATEGORIES = {
    "family",
    "pet",
    "habit",
    "schedule",
    "preference",
    "item",
    "health",
    "commitment",  # 未兑现承诺/待办状态层（12-08）：active=False 隔离，不进召回
    "other",
}

# 承诺状态机：open（待办）→ done（已完成）/ broken（食言）；可回退重开。
_OPEN_LOOP_STATUSES = ("open", "done", "broken")

_EXTRACT_PROMPT = """你是一个家庭信息抽取器。请从下面的"用户提问"和"AI回答"中，抽取出关于这个家庭的客观事实（成员、宠物、习惯、日程、偏好、物品位置、健康状况等）。
只输出一个 JSON 数组，每个元素为 {{"content":"事实陈述","category":"类别","tags":["关键词"]}}。
若没有任何家庭客观事实，输出空数组 []。
类别从以下选一：family(家庭成员)/pet(宠物)/habit(习惯)/schedule(日程)/preference(偏好)/item(物品位置)/health(健康)/other。
用户提问：{user}
AI回答：{assistant}
输出："""


# 否定标记（保守集：只收录语义明确的否定前缀，避免"不想/不要"误判为事实否定）
_NEG_MARKERS = ("不", "没", "没有", "无", "非", "并非", "不再", "没在", "没用")

# 通用意图门（共享词误召回防护）：用户问的是天气/时间/设备/导航/交易等通用任务时，
# 即使 embedding 因共享实体（如"武汉"）与家庭事实相似，也不注入家庭记忆。
# 若 query 明确带了家庭成员/家庭主体词则直接放行——"母亲的公司附近有什么交通设施"
# 含"附近"但属于合法家庭问句，不能被通用意图门误杀。
_GENERIC_INTENT_PATTERNS = (
    re.compile(r"(天气|气温|下雨|预报|空气质量)"),
    re.compile(r"(几点|现在.*时间|今天.*日期|星期几)"),
    re.compile(r"(电量|充电|蓝牙|wifi|无线网|空调|音量|重启|关机)"),
    re.compile(r"(路线|导航|怎么走|订票|机票|酒店|餐厅|银行|快递|订单|淘宝)"),
    re.compile(r"(挂号|医院预约|看病)"),
    re.compile(r"(翻译|新闻|股票|比赛|球队|数学题)"),
    re.compile(r"(推荐.{0,8}(电影|剧|书|音乐)|看什么(电影|剧))"),
)
_FAMILY_SUBJECTS = (
    "爸爸", "父亲", "妈妈", "母亲", "爷爷", "祖父", "奶奶", "祖母",
    "哥哥", "兄长", "弟弟", "妹妹", "孩子", "儿子", "女儿",
    "家里", "我家", "家人", "老婆", "老公", "猫", "狗",
)


def _is_generic_intent(query):
    """True=纯通用任务问句，不该召回家庭事实。零 token、纯规则。"""
    q = str(query or "")
    if not q:
        return False
    if any(s in q for s in _FAMILY_SUBJECTS):
        return False
    return any(p.search(q) for p in _GENERIC_INTENT_PATTERNS)


def _has_neg(text):
    t = text or ""
    return any(m in t for m in _NEG_MARKERS)


def _cosine(a, b):
    a = np.asarray(a, dtype=np.float32)
    b = np.asarray(b, dtype=np.float32)
    na = float(np.linalg.norm(a))
    nb = float(np.linalg.norm(b))
    if na == 0 or nb == 0:
        return 0.0
    return float(np.dot(a, b) / (na * nb))


def _parse_facts(text):
    """鲁棒解析抽取输出为事实 list；非法/缺失整体降级为 []。"""
    if not text:
        return []
    m = re.search(r"\[.*\]", text, re.DOTALL)
    if not m:
        return []
    try:
        arr = json.loads(m.group(0))
    except Exception:
        return []
    if not isinstance(arr, list):
        return []
    out = []
    for item in arr:
        if not isinstance(item, dict):
            continue
        content = (item.get("content") or "").strip()
        if len(content) < 2:
            continue
        cat = item.get("category") or "other"
        if cat not in _CATEGORIES:
            cat = "other"
        tags = item.get("tags") or []
        if isinstance(tags, str):
            tags = [t.strip() for t in tags.split(",") if t.strip()]
        if not isinstance(tags, list):
            tags = []
        out.append({"content": content, "category": cat, "tags": [str(t) for t in tags][:8]})
    return out


class FamilyRAG:
    def __init__(self, config):
        cfg = (config.get("FamilyRAG", {}) or {}) if isinstance(config, dict) else {}
        self.enabled = bool(cfg.get("enabled", False))
        self.top_k = int(cfg.get("top_k", 5))
        emb_cfg = (cfg.get("embedding") or {}) or {}
        # 默认本地 fastembed + bge-small-zh-v1.5 真语义（离线隐私，与 TourismKB/BrandKB 同款）；
        # 容器无 fastembed 时 create_embedding_instance 抛错，下方已兜底回退 LocalHashEmbedding。
        emb_type = emb_cfg.get("type", "local-st")
        try:
            self.embedding = create_embedding_instance(emb_type, emb_cfg)
        except Exception as e:
            logger.bind(tag=TAG).warning(f"embedding 初始化失败，降级 local: {e}")
            self.embedding = create_embedding_instance("local", {})
        # 当前 provider 标识：用于向量迁移（切换后端时对已存事实重算 vec）
        self._emb_type = getattr(self.embedding, "type_key", emb_type)
        self._migrate_lock = threading.Lock()
        self._migrate_ts = {}
        # 相关度闸门（默认 0 = 不过滤，保持旧行为；阈值由配置显式开启）：
        # 不同 embedding 后端的余弦分布差异极大，硬编码阈值会误伤，故默认关。
        # 实测（bge-small-zh-v1.5，24 条相关问句 + 20 条无关问句）：
        #   相关 top1 min=0.481 / 中位=0.674；无关 top1 max=0.389 / 中位=0.294
        #   ⇒ min_score=0.40 时召回 24/24 且无关泄漏 0/20 ⇒ 生产配 0.40，rel_gap=0.12。
        self.min_score = float(cfg.get("min_score", 0.0) or 0.0)
        # 相对衰减：仅保留不显著逊于 top1 的条目（top1 - rel_gap 为下限），
        # 避免"一条准 + 四条陪跑噪声"一起进 prompt。0 = 不启用。
        self.rel_gap = float(cfg.get("rel_gap", 0.0) or 0.0)
        ext = (cfg.get("extract") or {}) or {}
        self.extract_enabled = bool(ext.get("enabled", True))
        self.extract_depth = int(ext.get("trigger_depth", 0))
        self.extract_timeout = float(ext.get("timeout", 8.0))
        # 矛盾自检测（自进化②，纯本地零 token）：用已算好的 embedding 向量 + 否定词启发式，
        # 在新事实入库时与同设备既有事实比对，发现"高相似但语义打架"的疑似矛盾。
        # 不做 LLM 仲裁（守零 token），只标记 conflict + 关联 conflict_with，供人工/后续消解。
        self.conflict_detect = bool(cfg.get("conflict_detect", True))
        # R1 触发比对下限（与既有事实相似才进入矛盾判定）
        self.conflict_sim = float(cfg.get("conflict_sim", 0.55))
        # R2 近重复/疑似纠错阈值（bge 实测：无关对<0.45、同主题不同值对 0.68~0.85，
        # 故 0.78 能抓近重复/纠错且不误伤无关事实；仍可能把同主题不同事实标为"待核"，属低精 review 信号）
        self.conflict_dup_sim = float(cfg.get("conflict_dup_sim", 0.78))
        # 矛盾自动消解（可选）：检测后按策略自动打决议标记。默认 off（保持只标记不仲裁的零 token 行为）；
        # 开启 keep_both/merge/override 时检测即自动决议，但保留 conflict=True 以维持可观测性。
        # 零 token：仅本地标记，不调 LLM、不静默覆盖（override=软淘汰对端，不删、可回退）。
        self.conflict_auto_resolve = (cfg.get("conflict_auto_resolve") or "off")
        # 通用意图门：默认开，挡共享词误召回；可通过 FamilyRAG.intent_gate=false 关闭。
        self.intent_gate = bool(cfg.get("intent_gate", True))
        # 时间衰减（行业"遗忘曲线"的零 token 版）：只调检索排序，不改/不删事实。
        _decay = (cfg.get("decay") or {}) or {}
        self.decay_enabled = bool(_decay.get("enabled", False))
        self.decay_half_life_days = max(1.0, float(_decay.get("half_life_days", 180)))
        self.decay_floor = min(1.0, max(0.0, float(_decay.get("floor", 0.25))))
        # 11月范式·卡位C 记忆可信层：每条事实打 provenance（explicit 用户明说 / inferred 模型抽取）
        # + confidence。只加元数据、不改召回排序（零行为变化），供管理 API / 导出 / 审计区分
        # "用户明说的事实"与"模型推断的结论"——Anthropic 11月与斯坦福报告均要求二者严格区分。
        # 默认 inferred_confidence=0.6（抽取结论降权展示），explicit 恒为 1.0。
        _prov = (cfg.get("provenance") or {}) or {}
        self.provenance_enabled = bool(_prov.get("enabled", True))
        self.inferred_confidence = min(1.0, max(0.0, float(_prov.get("inferred_confidence", 0.6))))
        self.extract_llm_block = (
            ext.get("llm")
            or (config.get("selected_module", {}) or {}).get("LLM")
            or "OpenAILLM"
        )
        self._dir = os.path.join(get_project_dir(), "data", "family_rag")
        self._lock = threading.RLock()
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="famrag")
        # 加固：内存缓存 + 异步落盘。锁只护内存变更，磁盘 IO 全移出事件循环，
        # 避免慢盘持锁冻结 loop 触发看门狗自杀（旧实现在持锁内直接 _load/_save 做阻塞磁盘 IO）。
        self._mem = {}
        # RLock（可重入）：upsert/remove/clear 在持锁内会调用 _get_mem（同样取此锁），须可重入否则自锁死锁。
        self._io_lock = threading.RLock()
        self._test_llm = None
        self._llm_cache = {}
        self._llm_lock = threading.Lock()

        # 启动预热 embedding：local-st(bge) 首次 embed 要加载模型，实测 ~295ms 同步阻塞。
        # 单例在「连接初始化」阶段构造（此时设备尚未说话），此时同步加载一次，把这段
        # 一次性开销从首轮真实对话的 render() 挪到连接建立期——用户无感，首包不再被拖 0.3s。
        # 必须同步（而非丢后台线程）：否则首轮 render 与加载线程争抢模型锁，仍会等满 295ms。
        # 任何失败静默降级。enabled=false 时不加载，避免为未启用家庭知识的部署常驻模型内存。
        if self.enabled:
            self._warmup_embedding()

    def _warmup_embedding(self):
        """加载 embedding 模型（首次 embed 触发 LocalSTEmbedding._load_model）。"""
        try:
            self.embedding.embed(["预热"])
        except Exception:
            pass

    # ---- 测试注入点 ----
    def _set_test_llm(self, inst):
        self._test_llm = inst

    # ---- 存储 ----
    def _path(self, device_id):
        did = normalize_device_id(device_id)
        return os.path.join(self._dir, f"{did}.json")

    def _load(self, device_id):
        p = self._path(device_id)
        try:
            if not os.path.exists(p):
                return {"facts": []}
            with open(p, "r", encoding="utf-8", errors="replace") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return {"facts": []}
            return data
        except Exception as e:
            logger.bind(tag=TAG).warning(f"家庭知识读取失败(降级空): {e}")
            return {"facts": []}

    def _save(self, device_id, data):
        p = self._path(device_id)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, p)

    # ---- 内存缓存 + 异步落盘（加固：磁盘 IO 不再持锁阻塞事件循环） ----
    def _get_mem(self, did):
        """取内存缓存(没有则从磁盘加载一次)。锁只护内存；冷 miss 的磁盘读每设备每进程仅一次。"""
        with self._io_lock:
            data = self._mem.get(did)
            if data is None:
                data = self._load(did)
                self._mem[did] = data
            return data

    # ---- 录入（内部/抽取调用） ----
    def add_fact(self, device_id, content, category="", tags=None,
                 provenance="explicit", source_query="",
                 source_turn_id="", expected_revision=None):
        """录入/更新一条家庭事实（供对话抽取调用）。返回是否成功写入。

        provenance: explicit=用户明说 / inferred=模型抽取（默认 explicit 保持旧行为）。
        source_query: inferred 时记录触发抽取的原始问句（截断），供审计溯源。
        source_turn_id: 触发该事实的对话轮次标识（可选），与 source_query 一起构成来源链。
        expected_revision: 轻量乐观锁（可选）——仅显式传入才校验，不匹配则拒绝写入。
        """
        return self.upsert_fact(
            device_id, content, category, tags,
            provenance=provenance, source_query=source_query,
            source_turn_id=source_turn_id, expected_revision=expected_revision,
        ) is not None

    # ---- 矛盾自检测（自进化②，纯本地零 token） ----
    def detect_conflicts(self, new_vec, new_content, new_id, facts):
        """新事实入库前，与既有事实比对疑似矛盾。返回冲突事实 id 列表（可能为空）。

        零 token：仅用已算好的 embedding 向量（新事实无论如何都会 embed）做余弦，
        不调用任何 LLM。        两条启发式规则：
          R1 高相似 + 单边否定（has_neg 异或）→ 强矛盾（如「爸爸对花粉过敏」vs「爸爸不对花粉过敏」）；
          R2 极高相似(>=conflict_dup_sim) → 近重复/疑似纠错，标记待核（低精 review 信号，可能含同主题不同事实）。
        只标记不仲裁、不删除、不覆盖：记忆层学会"注意到"矛盾，而非静默双存或让末句覆盖。
        """
        if not self.conflict_detect or not new_vec:
            return []
        out = []
        neg_new = _has_neg(new_content)
        for f in facts:
            if f.get("id") == new_id:
                continue
            fv = f.get("vec")
            if not fv or len(fv) != len(new_vec):
                continue
            sim = _cosine(new_vec, fv)
            if sim < self.conflict_sim:
                continue
            if _has_neg(f.get("content", "")) != neg_new:
                out.append(f.get("id"))
                continue
            if sim >= self.conflict_dup_sim:
                out.append(f.get("id"))
        return out

    # ---- 管理 API 友好方法（小程序主动录入/管理） ----
    @staticmethod
    def _clean_fact(f):
        """去掉向量，返回可对外暴露的条目。"""
        return {
            "id": f.get("id"),
            "content": f.get("content", ""),
            "category": f.get("category", "other"),
            "tags": list(f.get("tags", [])),
            "ts": f.get("ts", 0),
            "weight": f.get("weight", 1.0),
            "active": f.get("active", True),
            "pending_correction": bool(f.get("pending_correction", False)),
            "source_query": f.get("source_query", ""),
            # 轻量 revision（12-06 规格）：来源轮次 id + 版本号，供管理页/导出/审计
            # 逐条核查"这条事实来自哪轮、被更新过几次"。旧事实时回落到空/0。
            # 与 provenance 一样只加元数据，不参与召回排序（零行为变化）。
            "source_turn_id": f.get("source_turn_id", ""),
            "revision": int(f.get("revision") or 0),
            # 未兑现承诺/待办状态层（12-08）：仅承诺条目带此字段，状态层可见、永不召回。
            "open_loop": (
                {k: v for k, v in f.get("open_loop", {}).items()
                 if k in ("object", "due_at", "status", "created_at", "closed_at")}
                if isinstance(f.get("open_loop"), dict) else {}
            ),
            # 记忆可信层：明说 vs 抽取的来源与可信度（旧事实无此字段时回落 explicit/1.0）
            "provenance": f.get("provenance", "explicit"),
            "confidence": f.get("confidence", 1.0),
            "conflict": bool(f.get("conflict", False)),
            "conflict_with": list(f.get("conflict_with", []) or []),
            "superseded_by": f.get("superseded_by", ""),
            "resolved": bool(f.get("resolved", False)),
            "resolution": f.get("resolution", ""),
            "resolved_by": f.get("resolved_by", ""),
            "resolved_at": f.get("resolved_at", 0),
            # 关系终止软挂起：不删数据，恢复可精确回退
            "suspend_reason": f.get("suspend_reason", ""),
            "suspend_by": f.get("suspend_by", ""),
            "suspend_ts": int(f.get("suspend_ts") or 0),
        }

    def list_facts(self, device_id):
        """返回该设备全部家庭知识条目（不含向量），按录入时间倒序。任何异常返回 []。"""
        try:
            data = self._get_mem(normalize_device_id(device_id))
            facts = [self._clean_fact(f) for f in data.get("facts", [])]
            facts.sort(key=lambda x: x.get("ts", 0), reverse=True)
            return facts
        except Exception:
            return []

    def list_pending_corrections(self, device_id):
        """纠错记忆闭环：列出待人工复核的纠错候选（pending_correction=True）。

        供复核 API / 管理界面消费；候选 active=False、不进正式召回，只有经
        ``approve_correction`` 显式转正才生效。任何异常返回 []。零 token。
        """
        try:
            return [f for f in self.list_facts(device_id) if f.get("pending_correction")]
        except Exception:
            return []

    def get_conflicts(self, device_id):
        """观测出口：返回该设备所有「潜在矛盾」分组（去重双向对）。

        每条 group = {"pair":[id_a,id_b], "facts":[clean_a, clean_b]}；
        facts 含 conflict / resolved / resolution 等字段，供人工复核/管理界面消费。
        零 token：纯内存比对，不调 LLM。异常返回 []。
        """
        try:
            did = normalize_device_id(device_id)
            data = self._get_mem(did)
            facts = data.get("facts", [])
            by_id = {f.get("id"): f for f in facts}
            seen = set()
            groups = []
            for f in facts:
                if not f.get("conflict"):
                    continue
                for pid in (f.get("conflict_with") or []):
                    pair = tuple(sorted([f.get("id"), pid]))
                    if pair in seen:
                        continue
                    seen.add(pair)
                    peer = by_id.get(pid)
                    if peer is None:
                        continue
                    groups.append(
                        {
                            "pair": list(pair),
                            "facts": [self._clean_fact(f), self._clean_fact(peer)],
                        }
                    )
            return groups
        except Exception:
            return []

    def resolve_conflict(self, device_id, fact_id, strategy="keep_both", resolver="human"):
        """手动处置钩子（零 token，绝不静默覆盖/删除原始事实）。

        策略（默认 keep_both = 最保守，零数据损失）：
          - keep_both：双存，仅清除 conflict 标记 + 记决议（复核后确认保留双方）；
          - merge    ：同 keep_both 但标记 resolution='merge'（真实文本合并由后续手动 upsert 完成，本方法不拼内容、不调 LLM）；
          - override ：fact_id 为胜方，对端事实软淘汰（active=False + superseded_by），不物理删除（可回退）。
        所有策略均清除 conflict 标记并写 resolved/resolved_by/resolved_at。异常返回 False。
        """
        if not device_id or not fact_id:
            return False
        strategy = (strategy or "keep_both").lower()
        if strategy not in ("keep_both", "override", "merge"):
            strategy = "keep_both"
        did = normalize_device_id(device_id)
        now = int(time.time())
        try:
            with self._io_lock:
                data = self._get_mem(did)
                facts = data.get("facts", [])
                target = next((f for f in facts if f.get("id") == fact_id), None)
                if target is None:
                    return False
                peers = [
                    f
                    for f in facts
                    if f.get("id") in (target.get("conflict_with") or [])
                ]
                if strategy == "override":
                    target["conflict"] = False
                    target["active"] = True
                    target["resolved"] = True
                    target["resolution"] = "override"
                    target["resolved_by"] = resolver
                    target["resolved_at"] = now
                    for p in peers:
                        p["active"] = False
                        p["superseded_by"] = fact_id
                        p["conflict"] = False
                        p["resolved"] = True
                        p["resolution"] = "override"
                        p["resolved_by"] = resolver
                        p["resolved_at"] = now
                else:
                    target["conflict"] = False
                    target["resolved"] = True
                    target["resolution"] = strategy
                    target["resolved_by"] = resolver
                    target["resolved_at"] = now
                    for p in peers:
                        p["conflict"] = False
                        p["resolved"] = True
                        p["resolution"] = strategy
                        p["resolved_by"] = resolver
                        p["resolved_at"] = now
                snapshot = copy.deepcopy(data)
            # 锁外磁盘写（与既有方法一致的加固范式）
            self._save(did, snapshot)
            try:
                METRICS.inc(
                    "fuguoai_family_rag_resolved_total",
                    labels={"device_id": did, "strategy": strategy},
                )
                METRICS.set_gauge(
                    "fuguoai_family_rag_facts", len(facts), labels={"device_id": did}
                )
            except Exception:
                pass
            logger.bind(tag=TAG).info(
                f"家庭知识冲突已处置 device={did} fact={fact_id} strategy={strategy} resolver={resolver}"
            )
            return True
        except Exception as e:
            logger.bind(tag=TAG).warning(f"家庭知识冲突消解失败: {e}")
            return False

    def upsert_fact(self, device_id, content, category="", tags=None,
                    provenance="explicit", source_query="",
                    source_turn_id="", expected_revision=None):
        """主动录入/更新一条家庭事实。返回完整条目 dict（含 id）或 None（失败/内容过短）。

        相同 content 的 sha1 相同 => 视为同一条，更新其 category/tags/vec/ts/weight（不新增副本）；
        不同 content 各自独立。供小程序「家庭知识」管理页调用。
        provenance=explicit（用户明说，confidence=1.0）/ inferred（模型抽取，confidence 取配置）。
        source_turn_id: 来源轮次 id（抽取路径自动填确定性指纹），逐条可核查"来自哪一轮"。
        expected_revision: 轻量乐观锁——传入时若与当前 revision 不符则拒绝写入（返回 None）；
          不传（默认 None）则照常覆盖，保持既有行为。仅新建时忽略该参数。
        """
        did = normalize_device_id(device_id)
        if not self.enabled:
            return None
        content = (content or "").strip()
        if len(content) < 2:
            return None
        fid = hashlib.sha1(content.encode("utf-8")).hexdigest()[:16]
        try:
            vec = self.embedding.embed([content])[0]
        except Exception as e:
            logger.bind(tag=TAG).warning(f"embedding 失败(跳过录入): {e}")
            return None
        if not vec or all(float(x) == 0.0 for x in vec):
            logger.bind(tag=TAG).warning("embedding 返回零向量(跳过录入)")
            return None
        cat = (category or "other")
        if cat not in _CATEGORIES:
            cat = "other"
        if isinstance(tags, str):
            tags = [t.strip() for t in tags.split(",") if t.strip()]
        tags = list(tags or [])
        # 记忆可信层：explicit 恒 1.0；inferred 取配置降权。非法值一律回落 explicit。
        prov = str(provenance or "explicit").lower()
        if prov not in ("explicit", "inferred"):
            prov = "explicit"
        conf = 1.0 if prov == "explicit" else self.inferred_confidence
        src_q = str(source_query or "")[:200]
        src_turn = str(source_turn_id or "")[:128]
        now = int(time.time())
        try:
            with self._io_lock:
                data = self._get_mem(did)
                facts = data.setdefault("facts", [])
                existing = next((f for f in facts if f.get("id") == fid), None)
                if existing:
                    # 轻量乐观锁（12-06 规格）：显式传 expected_revision 时，值不符则拒绝写入。
                    # 不传（None）则照常覆盖——旧行为零变化；并发写者可用它做 CAS。
                    if expected_revision is not None:
                        try:
                            cur_rev = int(existing.get("revision") or 0)
                        except (TypeError, ValueError):
                            cur_rev = 0
                        if cur_rev != int(expected_revision):
                            logger.bind(tag=TAG).warning(
                                f"家庭知识 revision 冲突(拒绝覆盖) device={did} "
                                f"expected={expected_revision} current={cur_rev}"
                            )
                            return None
                    existing["ts"] = now
                    existing["weight"] = min(2.0, float(existing.get("weight", 1.0)) + 0.1)
                    existing["category"] = cat
                    existing["tags"] = list(tags)
                    existing["vec"] = vec
                    existing["emb_type"] = self._emb_type
                    # 轻量 revision：每次成功覆盖递增 1（旧事实无字段视作 0 → 1）。
                    try:
                        existing["revision"] = int(existing.get("revision") or 0) + 1
                    except (TypeError, ValueError):
                        existing["revision"] = 1
                    # 来源轮次：仅显式传入时刷新（抽取路径每次带新指纹）；不传则保留旧值。
                    if src_turn:
                        existing["source_turn_id"] = src_turn
                    # 可信层：明说优先于抽取——若该事实此前是 inferred，被用户明说覆盖时升级为 explicit。
                    # 反向不降级（已有 explicit 不会被 inferred 抽取覆盖成低可信）。
                    old_prov = str(existing.get("provenance", "explicit")).lower()
                    if prov == "explicit" or old_prov == "inferred":
                        existing["provenance"] = prov
                        existing["confidence"] = conf
                        if src_q:
                            existing["source_query"] = src_q
                    fact = existing
                else:
                    fact = {
                        "id": fid,
                        "content": content,
                        "category": cat,
                        "tags": list(tags),
                        "vec": vec,
                        "emb_type": self._emb_type,
                        "ts": now,
                        "weight": 1.0,
                        "provenance": prov,
                        "confidence": conf,
                        "revision": 1,  # 轻量 revision：新建即 1
                    }
                    if src_q:
                        fact["source_query"] = src_q
                    if src_turn:
                        fact["source_turn_id"] = src_turn
                    facts.append(fact)
                    # ── 矛盾自检测（仅新插入时跑；更新已有事实跳过）──
                    conflicts = self.detect_conflicts(vec, content, fid, facts)
                    if conflicts:
                        fact["conflict"] = True
                        fact["conflict_with"] = list(conflicts)
                        for cid in conflicts:
                            ef = next((x for x in facts if x.get("id") == cid), None)
                            if ef is not None:
                                ef["conflict"] = True
                                cw = set(ef.get("conflict_with", []) or [])
                                cw.add(fid)
                                ef["conflict_with"] = list(cw)
                        # 矛盾自动消解（可选）：检测后按策略立刻打决议标记；仍保留 conflict=True 以维持可观测性。
                        auto = (self.conflict_auto_resolve or "off").lower()
                        if auto in ("keep_both", "merge", "override"):
                            fact["resolved"] = True
                            fact["resolution"] = "auto_" + auto
                            fact["resolved_by"] = "auto"
                            fact["resolved_at"] = now
                            if auto == "override":
                                for cid in conflicts:
                                    efa = next((x for x in facts if x.get("id") == cid), None)
                                    if efa is not None:
                                        efa["active"] = False
                                        efa["superseded_by"] = fid
                                        efa["resolved"] = True
                                        efa["resolution"] = "auto_" + auto
                                        efa["resolved_by"] = "auto"
                                        efa["resolved_at"] = now
                            else:
                                for cid in conflicts:
                                    efa = next((x for x in facts if x.get("id") == cid), None)
                                    if efa is not None:
                                        efa["resolved"] = True
                                        efa["resolution"] = "auto_" + auto
                                        efa["resolved_by"] = "auto"
                                        efa["resolved_at"] = now
                        try:
                            METRICS.inc(
                                "fuguoai_family_rag_conflict_total",
                                labels={"device_id": did},
                            )
                        except Exception:
                            pass
                        logger.bind(tag=TAG).warning(
                            f"家庭知识潜在冲突 device={did}: new='{content}' vs {conflicts}"
                        )
                snapshot = copy.deepcopy(data)
            # 锁外做磁盘写：避免持锁做阻塞 IO 冻结事件循环（原实现在锁内 _load/_save）。
            # 读路径已改为内存缓存(_get_mem)，热路径不再碰磁盘。
            self._save(did, snapshot)
            try:
                METRICS.set_gauge(
                    "fuguoai_family_rag_facts",
                    len(facts),
                    labels={"device_id": did},
                )
            except Exception:
                pass
            return self._clean_fact(fact)
        except Exception as e:
            logger.bind(tag=TAG).warning(f"家庭知识写入失败: {e}")
            return None

    def add_pending_correction(self, device_id, content, source_query=""):
        """纠错记忆闭环（P4 延伸）：写入一条**待核纠错事实**，不进正式召回。

        与 upsert_fact 的区别（关键）：
          - 强制 ``active=False`` → ``retrieve`` 过滤掉，绝不污染对客 prompt 注入；
          - 带 ``pending_correction=True`` + ``source_query`` → 供人工复核来源；
          - 仍跑 detect_conflicts → 与旧事实形成矛盾对，走既有 ``get_conflicts`` /
            ``resolve_conflict`` 处置链（P1 消费者由此有数据源）。
        转正由 ``approve_correction`` 显式完成；本方法绝不自动采信用户纠错为事实。
        零 token（复用已算 embedding + 本地启发式）。异常返回 None。
        """
        did = normalize_device_id(device_id)
        if not self.enabled:
            return None
        content = (content or "").strip()
        if len(content) < 2:
            return None
        fid = "corr_" + hashlib.sha1(content.encode("utf-8")).hexdigest()[:16]
        try:
            vec = self.embedding.embed([content])[0]
        except Exception:
            return None
        if not vec or all(float(x) == 0.0 for x in vec):
            return None
        now = int(time.time())
        try:
            with self._io_lock:
                data = self._get_mem(did)
                facts = data.setdefault("facts", [])
                existing = next((f for f in facts if f.get("id") == fid), None)
                if existing:
                    # 同一纠错候选重复上报：只刷新时间，不重复插入、不直接转正
                    existing["ts"] = now
                    fact = existing
                else:
                    fact = {
                        "id": fid,
                        "content": content,
                        "category": "other",
                        "tags": ["纠错候选"],
                        "vec": vec,
                        "emb_type": self._emb_type,
                        "ts": now,
                        "weight": 1.0,
                        "active": False,             # 关键：不进正式召回
                        "pending_correction": True,  # 关键：标记待核
                        "source_query": str(source_query or "")[:200],
                    }
                    facts.append(fact)
                # 复用矛盾检测：纠错句含否定词，与旧正向事实易触发 R1 单边否定
                conflicts = self.detect_conflicts(vec, content, fid, facts)
                if conflicts:
                    fact["conflict"] = True
                    fact["conflict_with"] = list(conflicts)
                    for cid in conflicts:
                        ef = next((x for x in facts if x.get("id") == cid), None)
                        if ef is not None:
                            ef["conflict"] = True
                            cw = set(ef.get("conflict_with", []) or [])
                            cw.add(fid)
                            ef["conflict_with"] = list(cw)
                snapshot = copy.deepcopy(data)
            self._save(did, snapshot)
            try:
                METRICS.inc(
                    "fuguoai_family_rag_corrections_total", labels={"device_id": did}
                )
            except Exception:
                pass
            logger.bind(tag=TAG).info(
                f"纠错候选入库(待核) device={did} content='{content}' conflicts={conflicts}"
            )
            return self._clean_fact(fact)
        except Exception as e:
            logger.bind(tag=TAG).warning(f"纠错候选写入失败: {e}")
            return None

    def approve_correction(self, device_id, fact_id, supersede=True):
        """人工确认一条纠错候选转正（零 token，绝不自动调用）。

        - 把 pending 事实 ``active=True``、清 ``pending_correction``；
        - ``supersede=True`` 时把它的 ``conflict_with`` 对端旧事实软淘汰
          （active=False + superseded_by，可回退），避免新旧同进 prompt 打架；
        - 全部清除 conflict 标记并写 resolved 决议。
        异常返回 False。仅应由人工复核入口（API/管理）显式调用。
        """
        if not device_id or not fact_id:
            return False
        did = normalize_device_id(device_id)
        now = int(time.time())
        try:
            with self._io_lock:
                data = self._get_mem(did)
                facts = data.get("facts", [])
                target = next((f for f in facts if f.get("id") == fact_id), None)
                if target is None or not target.get("pending_correction"):
                    return False  # 只转正待核候选，防止误转正正式事实
                peers = [f for f in facts if f.get("id") in (target.get("conflict_with") or [])]
                target["active"] = True
                target["pending_correction"] = False
                target["conflict"] = False
                target["resolved"] = True
                target["resolution"] = "correction_approved"
                target["resolved_by"] = "human"
                target["resolved_at"] = now
                for p in peers:
                    p["conflict"] = False
                    p["resolved"] = True
                    p["resolution"] = "correction_superseded" if supersede else "correction_kept"
                    p["resolved_by"] = "human"
                    p["resolved_at"] = now
                    if supersede:
                        p["active"] = False
                        p["superseded_by"] = fact_id
                snapshot = copy.deepcopy(data)
            self._save(did, snapshot)
            try:
                METRICS.inc(
                    "fuguoai_family_rag_corrections_approved_total", labels={"device_id": did}
                )
            except Exception:
                pass
            logger.bind(tag=TAG).info(
                f"纠错候选转正 device={did} fact={fact_id} supersede={supersede}"
            )
            return True
        except Exception as e:
            logger.bind(tag=TAG).warning(f"纠错候选转正失败: {e}")
            return False

    def remove_fact(self, device_id, fact_id):
        """按 id 删除一条家庭知识；返回是否实际删除。"""
        if not fact_id:
            return False
        did = normalize_device_id(device_id)
        try:
            with self._io_lock:
                data = self._get_mem(did)
                facts = data.get("facts", [])
                new = [f for f in facts if f.get("id") != fact_id]
                if len(new) == len(facts):
                    return False
                data["facts"] = new
                snapshot = copy.deepcopy(data)
            # 锁外做磁盘写：避免持锁做阻塞 IO 冻结事件循环
            self._save(did, snapshot)
            try:
                METRICS.set_gauge(
                    "fuguoai_family_rag_facts",
                    len(new),
                    labels={"device_id": did},
                )
            except Exception:
                pass
            return True
        except Exception as e:
            logger.bind(tag=TAG).warning(f"家庭知识删除失败: {e}")
            return False

    # ---- 关系终止：软挂起 / 恢复（零 token，不删数据，可回退） ----
    def suspend_all(self, device_id, operator="user"):
        """把该设备全部 active=True 的家庭事实软挂起（active=False）。

        只动本来 active 的条目；本来 active=False 的（纠错候选 pending_correction、
        被 override 软淘汰的对端）保持原样、不写 suspend 标记，恢复时不会被误转正。
        每条记 suspend_reason/operator/ts，物理数据保留 → 可核查、可恢复。
        返回本次挂起条数；异常返回 0（fail-soft，不阻断关系终止状态落地）。
        """
        did = normalize_device_id(device_id)
        try:
            now = int(time.time())
            with self._io_lock:
                data = self._get_mem(did)
                facts = data.get("facts", [])
                n = 0
                for f in facts:
                    if not isinstance(f, dict) or not f.get("active", True):
                        continue
                    f["active"] = False
                    f["suspend_reason"] = "relationship_termination"
                    f["suspend_by"] = str(operator or "")[:80]
                    f["suspend_ts"] = now
                    n += 1
                if n == 0:
                    return 0
                snapshot = copy.deepcopy(data)
            self._save(did, snapshot)  # 锁外落盘，避免持锁阻塞事件循环
            return n
        except Exception as e:
            logger.bind(tag=TAG).warning(f"家庭记忆软挂起失败: {e}")
            return 0

    def restore_all(self, device_id, operator="user"):
        """恢复被关系终止软挂起的条目（只认 suspend_reason 标记）。

        精确回退：清掉 suspend_* 三个字段、active 置回 True。不带标记的条目
        （用户自己软淘汰的、待核纠错候选）一律不动。返回恢复条数；异常返回 0。
        """
        did = normalize_device_id(device_id)
        try:
            with self._io_lock:
                data = self._get_mem(did)
                facts = data.get("facts", [])
                n = 0
                for f in facts:
                    if not isinstance(f, dict):
                        continue
                    if f.get("suspend_reason") != "relationship_termination":
                        continue
                    f["active"] = True
                    f.pop("suspend_reason", None)
                    f.pop("suspend_by", None)
                    f.pop("suspend_ts", None)
                    n += 1
                if n == 0:
                    return 0
                snapshot = copy.deepcopy(data)
            self._save(did, snapshot)
            return n
        except Exception as e:
            logger.bind(tag=TAG).warning(f"家庭记忆恢复失败: {e}")
            return 0

    def clear(self, device_id):
        """清空该设备全部家庭知识；返回删除条数。"""
        did = normalize_device_id(device_id)
        try:
            with self._io_lock:
                data = self._get_mem(did)
                n = len(data.get("facts", []))
                data["facts"] = []
                snapshot = copy.deepcopy(data)
            # 锁外做磁盘写：避免持锁做阻塞 IO 冻结事件循环
            self._save(did, snapshot)
            try:
                METRICS.set_gauge(
                    "fuguoai_family_rag_facts", 0, labels={"device_id": did}
                )
            except Exception:
                pass
            return n
        except Exception as e:
            logger.bind(tag=TAG).warning(f"家庭知识清空失败: {e}")
            return 0

    # ---- 向量迁移（切换 embedding 后端时） ----
    def _ensure_vectors(self, device_id, data):
        """向量迁移：若某条事实的 emb_type 与当前 provider 不符（切换了 embedding 后端），

        就地用当前 provider 重算向量并落盘。provider 暂不可用（零向量）则跳过、下次重试，
        绝不破坏既有数据、绝不无限循环。返回（可能已更新的）data 引用。绝不抛异常。
        """
        facts = data.get("facts", []) if isinstance(data, dict) else []
        if not facts:
            return data
        now = time.time()
        with self._migrate_lock:
            last = self._migrate_ts.get(device_id, 0)
            if now - last < 60:  # 节流：provider 不可用时不每查重试
                return data
            self._migrate_ts[device_id] = now
        changed = False
        for f in facts:
            if f.get("emb_type") == self._emb_type:
                continue
            content = (f.get("content") or "").strip()
            if not content:
                continue
            try:
                vec = self.embedding.embed([content])[0]
            except Exception as e:
                logger.bind(tag=TAG).warning(f"向量迁移 embed 失败(跳过): {e}")
                vec = None
            if not vec or all(float(v) == 0.0 for v in vec):
                continue
            f["vec"] = vec
            f["emb_type"] = self._emb_type
            changed = True
        if changed:
            try:
                with self._io_lock:
                    snapshot = copy.deepcopy(data)
                # 锁外做磁盘写
                self._save(device_id, snapshot)
            except Exception as e:
                logger.bind(tag=TAG).warning(f"向量迁移落盘失败: {e}")
        return data

    # ---- 检索 ----
    @staticmethod
    def _cosine_topk(query_vec, facts, top_k, min_score=0.0, rel_gap=0.0, decay=None):
        """余弦 top-k。min_score/rel_gap 默认 0 = 不过滤（旧行为，零回归）。

        decay: 可选 callable(fact) -> 0..1，用于时间衰减排序；绝不改 fact 本身。
        返回保留的事实列表（按相似度降序，已截断 top_k）。
        """
        q = np.asarray(query_vec, dtype=np.float32)
        nq = float(np.linalg.norm(q))
        if nq == 0:
            return []
        q = q / nq
        scored = []
        for f in facts:
            fv = f.get("vec")
            if not fv or len(fv) != len(query_vec):
                continue
            v = np.asarray(fv, dtype=np.float32)
            nv = float(np.linalg.norm(v))
            if nv == 0:
                continue
            v = v / nv
            sim = float(np.dot(q, v))
            if decay is not None:
                try:
                    sim *= max(0.0, min(1.0, float(decay(f))))
                except Exception:
                    pass
            scored.append((sim, f))
        # 排除零重叠（完全不相关）的事实，避免噪声注入 prompt
        scored = [(s, f) for s, f in scored if s > 1e-9]
        scored.sort(key=lambda x: x[0], reverse=True)
        if not scored:
            return []
        # 相关度闸门：绝对下限 min_score 挡噪声；相对衰减 rel_gap 挡"远逊于 top1"的陪跑项。
        thr = float(min_score or 0.0)
        if rel_gap and rel_gap > 0:
            thr = max(thr, scored[0][0] - float(rel_gap))
        if thr <= 0:
            return [f for _, f in scored[:top_k]]
        kept = [f for s, f in scored if s >= thr]
        return kept[:top_k]

    def retrieve(self, device_id, query):
        """语义检索 top-k 家庭事实内容。任何异常返回 []。"""
        if not self.enabled or not query:
            return []
        did = normalize_device_id(device_id)
        data = self._get_mem(did)
        data = self._ensure_vectors(did, data)
        # active=False = 被 override 软淘汰的事实：仍保留在库（可回退），但不进 prompt 注入
        facts = [f for f in data.get("facts", []) if f.get("active", True)]
        if not facts:
            return []
        # 通用意图门：天气/时间/设备/导航等任务问句，不注入家庭事实（即使共享词相似）。
        if self.intent_gate and _is_generic_intent(query):
            try:
                METRICS.inc(
                    "fuguoai_family_rag_filtered_total",
                    value=float(len(facts)), labels={"device_id": did},
                )
            except Exception:
                pass
            return []
        try:
            qvec = self.embedding.embed([query])[0]
        except Exception:
            return []
        _decay_fn = None
        if self.decay_enabled:
            _now = int(time.time())
            _half = self.decay_half_life_days
            _floor = self.decay_floor

            def _decay_fn(f):
                ts = float(f.get("ts") or _now)
                age_days = max(0.0, (_now - ts) / 86400.0)
                return max(_floor, 0.5 ** (age_days / _half))

        top = self._cosine_topk(
            qvec, facts, self.top_k, self.min_score, self.rel_gap, decay=_decay_fn
        )
        try:
            METRICS.inc(
                "fuguoai_family_rag_retrieves_total", labels={"device_id": did}
            )
            # 被相关度闸门挡掉的条数（用于线上调优阈值：持续 >0 且召回不足则需下调）
            _dropped = max(0, len(facts) - len(top))
            if _dropped:
                METRICS.inc(
                    "fuguoai_family_rag_filtered_total",
                    value=float(_dropped),
                    labels={"device_id": did},
                )
        except Exception:
            pass
        return [f["content"] for f in top]

    # ---- 记忆状态层（可选、默认关；不改 retrieve/render 的既有行为） ----
    def retrieve_structured(self, device_id, query, include_former=True):
        """沿关系边展开的结构化检索（12-05/06/07 P1 零 token 子集）。

        与 retrieve() 的区别：
          - retrieve() 只返回 active=True 的 content 字符串，供 prompt 注入；本方法**不动它**；
          - 本方法先复用同一 embedding/top-k 取种子，再沿 superseded_by/conflict_with
            扩一跳，返回带 role=current|former|conflict 的条目，供管理 API / 体检 /
            未来"以前 vs 现在"展示层使用。不改任何召回排序权重。
        任何异常返回 []（fail-soft，宁可不召回）。
        """
        if not self.enabled or not query:
            return []
        try:
            from fuguoai_core.utils.memory_state import entries_for_display
            did = normalize_device_id(device_id)
            data = self._get_mem(did)
            data = self._ensure_vectors(did, data)
            all_facts = list(data.get("facts", []))
            # 种子检索完全复用 retrieve 的 active 过滤 + 相似度路径（零行为漂移）
            seeds = [f for f in all_facts if f.get("active", True)]
            if not seeds or (self.intent_gate and _is_generic_intent(query)):
                return []
            qvec = self.embedding.embed([query])[0]
            top = self._cosine_topk(qvec, seeds, self.top_k, self.min_score, self.rel_gap)
            return entries_for_display(all_facts, [str(f.get("id", "")) for f in top],
                                       include_former=include_former)
        except Exception:
            return []

    def register_derived_from(self, device_id, fact_id, source_ids):
        """零 token 血缘登记：给已有事实挂 derived_from=[源事实 id]（供 stale 传播）。

        只加 id 引用、不调 LLM/embedding。源不存在则忽略；返回是否写入。
        正常场景由上层在抽取/更正时显式调用，FamilyRAG 不自动推断血缘。
        """
        did = normalize_device_id(device_id)
        try:
            sids = [str(x) for x in (source_ids or []) if isinstance(x, str) and x]
            if not sids or not fact_id:
                return False
            with self._io_lock:
                data = self._get_mem(did)
                facts = data.get("facts", [])
                target = next((f for f in facts if f.get("id") == fact_id), None)
                if target is None:
                    return False
                cur = set(str(x) for x in (target.get("derived_from") or []) if isinstance(x, str))
                cur.update(sids)
                target["derived_from"] = sorted(cur)
                snapshot = copy.deepcopy(data)
            self._save(did, snapshot)
            return True
        except Exception:
            return False

    # ---- 未兑现承诺 / 待办状态层（12-08，零 token、不进召回） ----
    def add_open_loop(self, device_id, content, object_name="", due_at=0,
                      source_turn_id="", source_query=""):
        """登记一条"答应过要做的事"（承诺/待办），**永不进对客召回**。

        设计红线：
          - category=commitment + active=False → retrieve() 的 active 门天然隔离，
            memory_state.classify_active 归 hidden（永不召回），不改 retrieve 一字；
          - 只加元数据，不调 LLM（零 token）；对象/到期时相为纯字段；
          - 与 pending_correction 一样保留物理数据，可完成/食言/重开，绝不静默删除。
        返回 _clean_fact 条目或 None（失败/内容过短/embedding 异常）。
        """
        did = normalize_device_id(device_id)
        if not self.enabled:
            return None
        content = (content or "").strip()
        if len(content) < 2:
            return None
        fid = "loop_" + hashlib.sha1(content.encode("utf-8")).hexdigest()[:16]
        try:
            vec = self.embedding.embed([content])[0]
        except Exception:
            return None
        if not vec or all(float(x) == 0.0 for x in vec):
            return None
        now = int(time.time())
        try:
            due = int(due_at or 0)
        except (TypeError, ValueError):
            due = 0
        try:
            with self._io_lock:
                data = self._get_mem(did)
                facts = data.setdefault("facts", [])
                existing = next((f for f in facts if f.get("id") == fid), None)
                if existing:
                    # 同内容重复登记：只刷新到期时相（若给新值），不重开已完成状态。
                    loop = existing.setdefault("open_loop", {})
                    if due:
                        loop["due_at"] = due
                    existing["ts"] = now
                    fact = existing
                else:
                    fact = {
                        "id": fid,
                        "content": content,
                        "category": "commitment",
                        "tags": ["待办"],
                        "vec": vec,
                        "emb_type": self._emb_type,
                        "ts": now,
                        "weight": 1.0,
                        "active": False,              # 关键：不进召回
                        "provenance": "explicit",
                        "confidence": 1.0,
                        "revision": 1,
                        "open_loop": {
                            "object": str(object_name or "")[:80],
                            "due_at": due,
                            "status": "open",
                            "created_at": now,
                            "closed_at": 0,
                        },
                    }
                    if source_turn_id:
                        fact["source_turn_id"] = str(source_turn_id)[:128]
                    if source_query:
                        fact["source_query"] = str(source_query)[:200]
                    facts.append(fact)
                snapshot = copy.deepcopy(data)
            self._save(did, snapshot)
            # 进化样本：登记即记一条 open 事件（fail-soft，绝不影响登记主流程）。
            # 只记哈希/状态/到期，不记承诺原文；攒够真实样本才评估追问时机进化。
            try:
                from fuguoai_core.utils.open_loop_events import record_transition
                record_transition(did, fid, content, "open", due, now)
            except Exception:
                pass
            return self._clean_fact(fact)
        except Exception as e:
            logger.bind(tag=TAG).warning(f"承诺登记失败: {e}")
            return None

    def list_open_loops(self, device_id, status=""):
        """列出该设备承诺/待办（按状态筛选），按创建时间倒序。异常返回 []。零 token。"""
        try:
            did = normalize_device_id(device_id)
            facts = self.list_facts(did)
            out = [f for f in facts if f.get("category") == "commitment"
                   and isinstance(f.get("open_loop"), dict)]
            if status:
                out = [f for f in out if f.get("open_loop", {}).get("status") == status]
            out.sort(key=lambda x: x.get("open_loop", {}).get("created_at", x.get("ts", 0)),
                     reverse=True)
            return out
        except Exception:
            return []

    def update_open_loop(self, device_id, fact_id, status):
        """承诺状态流转 open→done/broken/重开 open（零 token，绝不删除数据）。

        仅认 category=commitment 且带 open_loop 的条目；非法 status 拒绝。
        返回更新后的 _clean_fact 或 None。done/broken 记 closed_at；重开清空 closed_at。
        """
        if str(status or "") not in _OPEN_LOOP_STATUSES:
            return None
        did = normalize_device_id(device_id)
        try:
            now = int(time.time())
            with self._io_lock:
                data = self._get_mem(did)
                facts = data.get("facts", [])
                target = next((f for f in facts
                               if f.get("id") == fact_id
                               and f.get("category") == "commitment"
                               and isinstance(f.get("open_loop"), dict)), None)
                if target is None:
                    return None
                loop = target["open_loop"]
                loop["status"] = str(status)
                loop["closed_at"] = now if status in ("done", "broken") else 0
                # 显式保持 active=False：状态流转绝不把承诺放回召回通道
                target["active"] = False
                try:
                    target["revision"] = int(target.get("revision") or 0) + 1
                except (TypeError, ValueError):
                    target["revision"] = 1
                snapshot = copy.deepcopy(data)
            self._save(did, snapshot)
            # 进化样本：每次状态流转记一条事件（fail-soft）。攒真实流转数据，
            # 为将来"承诺到期该不该追问"的时机进化备料；本版绝不驱动主动触发。
            try:
                from fuguoai_core.utils.open_loop_events import record_transition
                record_transition(
                    did, fact_id, str(target.get("content", "")), str(status),
                    int(loop.get("due_at") or 0), int(loop.get("created_at") or 0),
                )
            except Exception:
                pass
            return self._clean_fact(target)
        except Exception as e:
            logger.bind(tag=TAG).warning(f"承诺状态更新失败: {e}")
            return None

    def memory_state_snapshot(self, device_id):
        """只读体检：当前/历史/隐藏/stale/边计数（供 self-evolution health）。"""
        try:
            from fuguoai_core.utils.memory_state import snapshot as _snap
            did = normalize_device_id(device_id)
            return _snap(list(self._get_mem(did).get("facts", [])))
        except Exception:
            return {"counts": {}, "edges": 0, "stale": 0, "total": 0}

    def render(self, device_id, query):
        """渲染 <family_knowledge> 块；未启用/无相关事实返回空串。"""
        if not self.enabled:
            return ""
        try:
            facts = self.retrieve(device_id, query)
            if not facts:
                return ""
            block = "<family_knowledge>\n" + "\n".join(f"- {x}" for x in facts) + "\n</family_knowledge>"
            try:
                METRICS.inc(
                    "fuguoai_family_rag_injections_total",
                    labels={"device_id": str(device_id or "unknown")},
                )
            except Exception:
                pass
            return block
        except Exception as e:
            logger.bind(tag=TAG).warning(f"家庭知识渲染失败(降级空): {e}")
            return ""

    # ---- 抽取（三段式后台） ----
    def _extract_llm(self, config):
        if self._test_llm is not None:
            return self._test_llm
        block = self.extract_llm_block
        with self._llm_lock:
            inst = self._llm_cache.get(block)
            if inst is None:
                llm_cfg = (config.get("LLM") or {}).get(block)
                if not llm_cfg:
                    logger.bind(tag=TAG).warning(f"抽取 LLM 配置块缺失: {block}")
                    return None
                llm_type = llm_cfg.get("type", "openai")
                try:
                    inst = create_instance(llm_type, llm_cfg)
                    self._llm_cache[block] = inst
                except Exception as e:
                    logger.bind(tag=TAG).error(f"抽取 LLM 实例化失败: {e}")
                    return None
            return inst

    def extract_and_store(self, device_id, query, reply, config, source_turn_id=""):
        """同步抽取并入库（在线程池内调用）。返回新增条数。绝不抛异常。

        source_turn_id: 来源轮次标识。不传时用 device+query 的确定性指纹（零 token、
          可复现），供逐条核查"这条事实由哪句提问抽取而来"；连接层将来可显式传
          conn.session_id 覆盖，本方法兼容两种调用。
        """
        if not self.enabled or not self.extract_enabled:
            return 0
        if not query or not reply:
            return 0
        llm = self._extract_llm(config)
        if llm is None:
            return 0
        prompt = _EXTRACT_PROMPT.format(user=query, assistant=reply)
        try:
            parts = []
            for chunk in llm.response_no_stream(
                system_prompt="你是家庭信息抽取器，只输出 JSON 数组。",
                user_prompt=prompt,
            ):
                parts.append(chunk)
            raw = "".join(parts)
        except Exception as e:
            logger.bind(tag=TAG).warning(f"抽取 LLM 调用失败(降级跳过): {e}")
            METRICS.inc(
                "fuguoai_family_rag_extract_errors_total",
                labels={"device_id": str(device_id or "")},
            )
            return 0
        facts = _parse_facts(raw)
        if not facts:
            return 0
        # 来源轮次 id：显式传入优先；否则确定性指纹（device|query 的 sha1），
        # 同一提问复现同一 id，逐条可核查来源，不调 LLM（零 token）。
        turn_id = str(source_turn_id or "")[:128] or (
            "t_" + hashlib.sha1(
                f"{normalize_device_id(device_id)}|{query}".encode("utf-8")
            ).hexdigest()[:16]
        )
        n = 0
        for fa in facts:
            # 抽取的事实一律标 inferred + 记录触发问句，与管理页/小程序明说录入严格区分。
            if self.add_fact(
                device_id, fa["content"], fa["category"], fa.get("tags"),
                provenance="inferred", source_query=query,
                source_turn_id=turn_id,
            ):
                n += 1
        return n

    async def extract_async(self, device_id, query, reply, config, source_turn_id=""):
        """后台异步抽取：超时熔断三段式，绝不阻塞主对话。"""
        loop = asyncio.get_running_loop()
        try:
            return await asyncio.wait_for(
                loop.run_in_executor(
                    self._executor,
                    lambda: self.extract_and_store(
                        device_id, query, reply, config, source_turn_id,
                    ),
                ),
                timeout=self.extract_timeout,
            )
        except asyncio.TimeoutError:
            logger.bind(tag=TAG).warning(f"抽取超时(>{self.extract_timeout}s, 降级跳过)")
            METRICS.inc(
                "fuguoai_family_rag_extract_errors_total",
                labels={"device_id": str(device_id or "")},
            )
            return 0
        except Exception as e:
            logger.bind(tag=TAG).warning(f"抽取异常(降级跳过): {e}")
            return 0


_instance = None
_instance_lock = threading.Lock()


def _global_config():
    """从全局配置单例取配置（懒导入，避免顶层循环依赖）。

    服务启动时 server 已通过 config_holder.set_config 注入初始配置；
    此处回退用于在单例尚未初始化、且调用方未传 config 时仍能构造实例。
    """
    try:
        from fuguoai_core.utils.config_holder import get_config
        return get_config() or {}
    except Exception:
        return {}


def get_family_rag(config=None):
    """进程级单例；支持运行时热更新 enabled 开关。

    兼容两种用法：
    - 服务启动 `get_family_rag(self.config)`：首次初始化单例（config 必填语义）；
    - 路由处理器 `get_family_rag()`（无参）：直接返回已初始化的单例，
      未传 config 时【不】热更新开关，避免把单例 enabled 误改回 False。
    无参且单例尚未初始化时，从全局配置单例（config_holder）回退，保证可用。
    """
    global _instance
    with _instance_lock:
        if _instance is None:
            cfg = config if isinstance(config, dict) else _global_config()
            _instance = FamilyRAG(cfg)
        elif config is not None:
            # 仅显式传入 config 时才热更新开关
            fr_cfg = (config.get("FamilyRAG", {}) or {}) if isinstance(config, dict) else {}
            _instance.enabled = bool(fr_cfg.get("enabled", False))
            ext = (fr_cfg.get("extract") or {}) or {}
            _instance.extract_enabled = bool(ext.get("enabled", True))
        return _instance
