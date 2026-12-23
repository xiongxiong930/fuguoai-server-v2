"""隐式反馈捕获（自进化③）：从用户**行为**推断满意度，喂入 A/B 闭环晋升。

真进化动机
----------
``dialogue_eval`` 是"显式"评估（额外 LLM judge 打分），成本高且带主观偏差。而真实用户行为
本身就是最便宜的满意度信号，此前系统**完全没有采集**：

  - ``bargein``  : 用户打断 AI（``handleAbortMessage(from_bargein=True)``）→ 强负
    （回答太长 / 不对 / 不想听）；
  - ``repeat``   : 新一轮提问与上一轮高度相似 → 负（上一轮没答好 / 没听懂，用户不得不重问）；
  - ``negation`` : 新一轮含否定 / 不满词（"不对 / 错了 / 再说一遍 / 没听懂"）→ 负；
  - ``positive`` : 新一轮含确认词（"对 / 好的 / 谢谢 / 明白"）→ 正。

消费（act 闭环，而非仅测量）
-------------------------
把上一轮回答的隐式满意度（1-5）经 ``ab_promotion.observe(bucket, score)`` 喂入**同一个**
A/B 晋升引擎——让"晋升哪个变体"的依据同时包含 LLM judge 与真实用户行为：用户用脚投票的
变体（少打断 / 少重问 / 多确认）在统计上更容易被晋升。这是本模块与"只打点不消费"的本质区别。

约束（用户硬要求：不影响反应速度 / 不增加 token）
------------------------------------------------
  - **零 token**：纯本地启发式（字符串相似度 + 关键词表），**不调用任何 LLM**；
  - **零延迟**：主对话线程只做 O(1) 信号判定；指标上报 / 喂晋升引擎 / 可能的
    晋升 JSON 落盘全部提交到后台单线程（``_EXECUTOR``），对话线程零同步 I/O；
  - 重复判定用字符 bigram Jaccard + 阈值（默认 0.75）、且两问长度 >=3，防短句误判；
  - ``feed_neutral``：默认 false（有信号才喂）；judge 关闭的"纯隐式进化"模式下置 true，
    每轮上报 3.0 基线，使桶均值成为满意度率、样本稠密可达 min_samples；
  - 全部异常吞掉，绝不影响主对话 / 打断主流程。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, Optional

try:
    from fuguoai_core.utils.metrics import METRICS
except Exception:  # 极端情况下 metrics 不可用也不阻断主流程
    METRICS = None

TAG = "implicit_feedback"

# 零延迟护栏：主对话线程只做 O(1) 信号判定（字符串/字典），
# 所有上报 / 喂晋升引擎 / 写盘（_maybe_promote 可能落 JSON）一律移交本后台单线程，
# 保证不占用对话线程、不引入任何同步 I/O。max_workers=1 足够（事件稀疏且极快）。
_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="implicit")

# 否定 / 不满词（保守清单：只收录歧义低的短语，避免"不要停"这类误判）
_NEG_WORDS = (
    "不对", "不是的", "错了", "说错了", "答非所问", "重新说", "再说一遍",
    "没听懂", "听不懂", "太长了", "太啰嗦", "不要了", "没用",
)
# 确认 / 满意词
_POS_WORDS = (
    "对的", "好的", "嗯", "谢谢", "明白", "知道了", "可以", "不错", "很好", "太棒了",
)


def enabled(config: Optional[Dict[str, Any]]) -> bool:
    try:
        return bool(((config or {}).get("implicit_feedback", {}) or {}).get("enabled", False))
    except Exception:
        return False


def _cfg(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    try:
        return (config or {}).get("implicit_feedback", {}) or {}
    except Exception:
        return {}


def _norm(text: Optional[str]) -> str:
    """归一：去首尾空白、转小写、去所有空白字符。"""
    if not text:
        return ""
    return "".join(ch for ch in str(text).strip().lower() if not ch.isspace())


def _bigrams(text: Optional[str]) -> set:
    t = _norm(text)
    if not t:
        return set()
    if len(t) < 2:
        return {t}
    return {t[i:i + 2] for i in range(len(t) - 1)}


def similarity(a: Optional[str], b: Optional[str]) -> float:
    """字符 bigram Jaccard 相似度（0~1）。"""
    A, B = _bigrams(a), _bigrams(b)
    if not A or not B:
        return 0.0
    inter = len(A & B)
    union = len(A | B)
    return inter / union if union else 0.0


def _hit(text: Optional[str], words) -> Optional[str]:
    t = _norm(text)
    if not t:
        return None
    for w in words:
        if w in t:
            return w
    return None


def record_bargein(conn: Any) -> None:
    """用户打断 AI：标记一个待结算的强负信号（由下一轮 ``on_new_user_turn`` 消费）。

    只在 ``implicit_feedback.enabled`` 时生效；绝不抛异常。
    """
    try:
        if not enabled(getattr(conn, "config", None)):
            return
        conn._implicit_pending_bargein = True
    except Exception:
        pass


def on_new_user_turn(conn: Any, query: Optional[str], config: Optional[Dict[str, Any]]) -> None:
    """新用户轮开始时，结算**上一轮回答**的隐式满意度并喂入 A/B 晋升引擎。

    调用点：``ConnectionHandler.chat(depth==0)``，在写入新 user 消息之前。
    无论是否有信号都会更新 ``conn._implicit_prev_query`` 供下一轮判重复。绝不抛异常。
    """
    try:
        cfg = _cfg(config)
        if not bool(cfg.get("enabled", False)):
            return
        q = (query or "").strip()
        if not q:
            return

        bucket = getattr(conn, "_ab_bucket", "A") or "A"
        dev = getattr(conn, "device_id", "") or ""

        prev = getattr(conn, "_implicit_prev_query", None)
        bargein = bool(getattr(conn, "_implicit_pending_bargein", False))
        try:
            conn._implicit_pending_bargein = False
        except Exception:
            pass

        signals = []  # [(name, delta)]
        if bargein:
            signals.append(("bargein", -abs(float(cfg.get("bargein_penalty", 1.8)))))
        if prev:
            thr = float(cfg.get("repeat_similarity", 0.75))
            if len(_norm(prev)) >= 3 and similarity(prev, q) >= thr:
                signals.append(("repeat", -abs(float(cfg.get("repeat_penalty", 1.2)))))
        if _hit(q, _NEG_WORDS):
            signals.append(("negation", -abs(float(cfg.get("negation_penalty", 1.2)))))
        if _hit(q, _POS_WORDS):
            signals.append(("positive", abs(float(cfg.get("positive_bonus", 0.8)))))
        # ★ 语音卡顿信号（独立开关，默认关）：把本轮 TTS 最大段间隔作为负向
        # 信号喂给 loop 判据，让 A/B 晋升能感知"哪个桶卡顿少"。只在 gap
        # 明显超标时计入，避免正常段间隔抖动误判。不改现有信号语义。
        try:
            scfg = cfg.get("stutter_signal") or {}
            if bool(scfg.get("enabled", False)):
                max_gap = float(getattr(conn, "_tts_turn_max_gap", 0.0) or 0.0)
                thr = float(scfg.get("gap_threshold", 2.0))
                if max_gap >= thr:
                    signals.append(("stutter", -abs(float(scfg.get("penalty", 1.2)))))
        except Exception:
            pass

        # 记录本轮问题，供下一轮判重复
        try:
            conn._implicit_prev_query = q
        except Exception:
            pass

        # feed_neutral=false（默认）：只在有明确信号时上报，避免中性 3.0 稀释 judge 样本；
        # feed_neutral=true：每轮都上报（无信号=3.0 基线）——judge 关闭、纯隐式进化时用，
        # 使"桶均值"成为满意度率、样本稠密可达 min_samples，而不依赖 judge 的密集打分。
        if not signals and not bool(cfg.get("feed_neutral", False)):
            return

        score_val = 3.0
        for _, delta in signals:
            score_val += delta
        score_val = max(1.0, min(5.0, score_val))

        # ★ 主线程到此为止：只把结算任务丢给后台单线程后立即返回。
        #   指标上报 / 喂晋升引擎 / 可能的晋升 JSON 落盘全部在 _consume 里做，
        #   对话线程零同步 I/O、零额外延迟。
        try:
            _EXECUTOR.submit(
                _consume, conn, config, bucket, dev, score_val,
                [s for s, _ in signals], q,
            )
        except Exception:
            pass
    except Exception:
        pass


def _consume(conn, config, bucket, dev, score_val, names, q):
    """后台消费（单线程）：指标 + 喂 A/B 晋升引擎 + 日志。绝不抛异常。"""
    if METRICS is not None:
        for name in names:
            try:
                METRICS.inc(
                    "fuguoai_implicit_events_total",
                    labels={"type": name, "bucket": bucket},
                    help_text="隐式反馈事件计数(按类型/桶)",
                )
            except Exception:
                pass
        try:
            METRICS.set_gauge(
                "fuguoai_implicit_satisfaction",
                score_val,
                labels={"device_id": dev, "bucket": bucket},
                help_text="隐式满意度(1-5, 越高越好; 由用户行为推断)",
            )
        except Exception:
            pass

    # ── 方向B 事后效果回验：把本轮满意度喂给执行环观察窗（默认关，零行为变化）──
    try:
        from fuguoai_core.utils import posthoc_verification as pv
        pv.observe(config, float(score_val) / 5.0, dev)  # 1-5 归一到 [0,1]
    except Exception:
        pass

    # ── 消费：喂入同一个 A/B 闭环晋升引擎（这才是"进化"而非"测量"）──
    try:
        from fuguoai_core.utils.ab_promotion import get_ab_promotion
        # 强负面信号（bargein / 否定）：本轮回传否决引擎的"打断/不满率"信号。
        # 复合均分会掩盖「少数很棒 + 多数被打断」的双峰分布，故单独透传硬负面率，
        # 供晋升引擎做隐式 veto（纯本地统计、零 token）。
        hard_neg = ("bargein" in names) or ("negation" in names)
        # safety 恒 5：隐式信号不涉及安全维度，避免被 safety_gate 丢弃
        get_ab_promotion(config).observe(
            bucket,
            {"overall": score_val, "safety": 5, "neg_rate_signal": 1.0 if hard_neg else 0.0},
        )
    except Exception:
        pass

    # ── P4 全局经验采集（自进化聚合层数据源）：仍在后台线程、受 global_experience.enabled
    #    门控（默认关）、零 token、异常全吞。此前隐式明细用完即弃，这里补上可回溯数据源。
    try:
        from fuguoai_core.utils.global_experience import collect as _collect_ge
        _collect_ge(config, dev, bucket, q, names, score_val)
    except Exception:
        pass

    # ── 纠错记忆闭环（P4 延伸）：negation 轮提取待核纠错候选，写家庭 RAG pending 区。
    #    仍在后台线程、受 correction_loop.enabled 门控（默认关）、零 token、异常全吞。
    try:
        if "negation" in names:
            from fuguoai_core.utils.correction_loop import maybe_capture
            maybe_capture(config, dev, q, True)
    except Exception:
        pass

    # ── 自然语言记忆控制指令层（卡位 C）：识别"别记/忘掉/暂时别提"。
    #    后台线程、受 memory_control.enabled 门控（默认关）、零 token、异常全吞。
    #    只识别产出意图，**不执行删除/挂起**（守先别固，待确认后再接 Enforcement）。
    try:
        from fuguoai_core.utils.memory_control import record as _record_mc
        _record_mc(config, dev, q)
    except Exception:
        pass

    # ── 语音参数只读建议接线（档 A）：变化驱动，达标只产 proposed_pending_human 审计，
    #    绝不调用 write_instance_attrs / 不改 config/DB；受 voice_param_guard.enabled 门控
    #    （默认关）、零 token、异常全吞。
    try:
        from fuguoai_core.utils import voice_param_guard as _vpg
        _vpg.maybe_propose_from_feedback(config, dev, score_val, names, conn)
    except Exception:
        pass

    try:
        conn.logger.bind(tag=TAG).info(
            f"[IMPLICIT] bucket={bucket} score={score_val:.2f} signals={names} q='{(q or '')[:40]}'"
        )
    except Exception:
        pass
