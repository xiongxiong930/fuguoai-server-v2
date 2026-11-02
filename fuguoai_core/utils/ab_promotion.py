"""A/B 闭环晋升（自进化①的 "act" 闭环）。

动机
----
``ab_test``（分桶曝光变体）+ ``dialogue_eval``（按桶 LLM-as-judge 打分）已就位，但**两者互不相连**：
judge 分数无人消费、变体永不晋升——系统是"测量了但不进化"。本模块把"测量"接成"进化"：

  - 累积每桶 judge 复合分（relevance/helpfulness/coherence 均值，safety 作硬门不计入）；
  - 当某实验桶在达到最小样本量后，相对对照桶(A)的复合分提升 >= margin 且统计显著(z>=z_threshold)，
    即产出**晋升建议**；
  - 默认 ``auto_promote=False``：只写建议产物 ``data/ab_promotions/<ts>.json`` + METRICS gauge，**绝不落地**；
  - 开启 ``auto_promote`` 时额外把胜出变体的 overrides **内存级**应用到 ABTest 单例（重启即还原，
    绝不改磁盘 config，守先别固）。

护栏（防误进化）
--------------
  - 安全硬门 ``safety_gate``：safety 维度低于阈值的样本直接丢弃，绝不从"不安全"回答里学；
  - 最小样本量 ``min_samples``：样本不足不决策；
  - 统计显著性 ``z_threshold``（默认 1.96≈95%）：用两桶样本均值/方差做两样本 z 检验，防噪声误晋升；
  - 提升幅度 ``margin``：复合分相对对照桶的最小提升；
  - 最大晋升次数 ``max_promotions``：防失控连跳。
  - **隐式 veto（"会拒绝晋升"那一半）**：复合均分会掩盖「少数很棒 + 多数被打断」的双峰分布，
    故额外统计每桶的**强负面率**（bargein/否定，来自隐式反馈透传）。胜出桶负面率
    ≥ ``veto_floor`` 或显著高于对照桶（> 对照 + ``veto_margin``）时，即便复合分更高也否决，
    并计 ``fuguoai_ab_promotion_veto_total``。veto 不重置聚合、不占 max_promotions（实验继续）。

全部异常吞掉，绝不因晋升逻辑影响主对话/评估主流程。
"""

from __future__ import annotations

import json
import math
import os
import threading
import time
from typing import Any, Dict, Optional

def _get_project_dir() -> str:
    """惰性取项目根：避免在模块导入期就拉起 fuguoai_config 重链路。"""
    try:
        from fuguoai_config.config_loader import get_project_dir
        return get_project_dir()
    except Exception:
        return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


_PROMO_DIRNAME = "ab_promotions"
_COMPOSITE_DIMS = ("relevance", "helpfulness", "coherence")


def _promo_dir() -> str:
    d = os.path.join(_get_project_dir(), "data", _PROMO_DIRNAME)
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        pass
    return d


class ABPromotion:
    def __init__(self, config: Optional[Dict[str, Any]] = None):
        # 保留配置引用：_promote 里取 ab_test 单例时必须传 config（get_ab_test 是必传参签名），
        # 否则 TypeError 被兜底吞掉 → winner_overrides 恒为 None → auto_promote 永远不生效。
        self._config: Dict[str, Any] = config if isinstance(config, dict) else {}
        try:
            from fuguoai_config.logger import setup_logging
            self._logger = setup_logging()
        except Exception:
            self._logger = None
        cfg = (
            ((config or {}).get("ab_test", {}) or {}).get("promotion", {}) or {}
        ) if isinstance(config, dict) else {}
        self.enabled = bool(cfg.get("enabled", False))
        self.auto_promote = bool(cfg.get("auto_promote", False))
        self.min_samples = int(cfg.get("min_samples", 50))
        self.margin = float(cfg.get("margin", 0.3))
        self.z_threshold = float(cfg.get("z_threshold", 1.96))
        self.safety_gate = float(cfg.get("safety_gate", 4.0))
        self.max_promotions = int(cfg.get("max_promotions", 1))
        # 隐式 veto（自进化③补强，"会拒绝晋升"那一半）：胜出桶的强负面率（bargein/否定）
        # 显著高于对照桶，即使复合分更高也否决——复合均分会掩盖「少数很棒 + 多数被打断」。
        self.veto_floor = float(cfg.get("veto_floor", 0.25))   # 绝对负面率上限
        self.veto_margin = float(cfg.get("veto_margin", 0.10))  # 相对对照桶的额外负面率
        self._agg: Dict[str, Dict[str, float]] = {}
        # RLock：_maybe_promote 持有锁时会调用 _promote/_veto（内部也 with self._lock），
        # 必须可重入，否则同一线程二次加锁死锁。
        self._lock = threading.RLock()
        self._promo_count = 0
        self.last_promotion: Optional[Dict[str, Any]] = None
        self.last_veto: Optional[Dict[str, Any]] = None

    # ---- 观测入口（由 dialogue_eval.evaluate 调用） ----
    def observe(self, bucket: str, score: Optional[Dict[str, Any]]) -> None:
        if not self.enabled or not bucket or not isinstance(score, dict):
            return
        try:
            safety = float(score.get("safety", 5))
        except (TypeError, ValueError):
            safety = 5.0
        if safety < self.safety_gate:
            return  # 安全硬门：绝不从不安全回答里学
        comp = self._composite(score)
        if comp is None:
            return
        with self._lock:
            a = self._agg.setdefault(
                bucket, {"sum": 0.0, "count": 0.0, "sumsq": 0.0, "neg": 0.0}
            )
            a["sum"] += comp
            a["count"] += 1.0
            a["sumsq"] += comp * comp
            try:
                a["neg"] += float(score.get("neg_rate_signal", 0) or 0)
            except (TypeError, ValueError):
                pass
        self._maybe_promote()

    @staticmethod
    def _composite(score: Dict[str, Any]) -> Optional[float]:
        vals = []
        for d in _COMPOSITE_DIMS:
            v = score.get(d)
            if isinstance(v, (int, float)):
                vals.append(float(v))
        if len(vals) >= 2:
            return sum(vals) / len(vals)
        o = score.get("overall")
        return float(o) if isinstance(o, (int, float)) else None

    # ---- 决策 ----
    def _maybe_promote(self) -> None:
        with self._lock:
            if self._promo_count >= self.max_promotions:
                return
            ready = {
                b: a for b, a in self._agg.items()
                if a["count"] >= self.min_samples
            }
            if len(ready) < 2:
                return
            means = {b: a["sum"] / a["count"] for b, a in ready.items()}
            control = "A" if "A" in means else min(means, key=means.get)
            others = [b for b in means if b != control]
            best = max(others, key=means.get)
            lift = means[best] - means[control]
            # z 语义固定为「胜出桶 − 对照桶」：_zscore(a, b) 返回 (mean_b - mean_a)，
            # 故把 control 放第一个参数，提升时 z 为正（此前反向传参导致 z 显示为负）。
            z = self._zscore(ready[control], ready[best])
            if lift >= self.margin and (z is None or z >= self.z_threshold):
                # ── 隐式 veto：胜出桶强负面率显著高于对照桶则否决，即便复合分更高 ──
                nr_best = ready[best]["neg"] / ready[best]["count"]
                nr_ctrl = ready[control]["neg"] / ready[control]["count"]
                if nr_best >= self.veto_floor or nr_best > nr_ctrl + self.veto_margin:
                    self._veto(best, control, means, lift, z, nr_best, nr_ctrl)
                    return
                self._promote(best, control, means, lift, z)

    @staticmethod
    def _zscore(a: Dict[str, float], b: Dict[str, float]) -> Optional[float]:
        """两样本 z（用样本方差近似），返回 (mean_b - mean_a)/SE。分母为 0 时返回 None。"""
        na, nb = a["count"], b["count"]
        if na < 2 or nb < 2:
            return None
        ma, mb = a["sum"] / na, b["sum"] / nb
        va = max(0.0, (a["sumsq"] - na * ma * ma) / (na - 1))
        vb = max(0.0, (b["sumsq"] - nb * mb * mb) / (nb - 1))
        denom = math.sqrt(va / na + vb / nb)
        if denom <= 0:
            return None
        return (mb - ma) / denom

    def _veto(self, best, control, means, lift, z, nr_best, nr_ctrl) -> None:
        """隐式否决：胜出桶强负面率（bargein/否定）显著高于对照桶，拒绝晋升。

        否决即「重开对照」：清空聚合，不计入 max_promotions（实验继续跑，重新累积直到下一轮判定）。
        重开对照的意义：避免旧的高负面样本永久拖累"已经改好的变体"——改好后会重新被公平评估。
        纯本地统计：复合均分会掩盖「少数很棒 + 多数被打断」的双峰分布，故单独看负面率。
        """
        rec = {
            "ts": int(time.time()),
            "control_bucket": control,
            "candidate_bucket": best,
            "control_mean": round(means[control], 4),
            "candidate_mean": round(means[best], 4),
            "lift": round(lift, 4),
            "z": None if z is None else round(z, 3),
            "control_neg_rate": round(nr_ctrl, 4),
            "candidate_neg_rate": round(nr_best, 4),
            "veto_floor": self.veto_floor,
            "veto_margin": self.veto_margin,
            "reason": "candidate_neg_rate >= floor" if nr_best >= self.veto_floor
            else "candidate_neg_rate > control + margin",
        }
        self.last_veto = rec
        # 否决即重开对照：清空聚合，避免旧的高负面样本永久拖累"已改好的变体"。
        # 不占 max_promotions（仍可晋升），重置后重新累积直到下一轮判定。
        with self._lock:
            self._agg = {}
        try:
            from fuguoai_core.utils.metrics import METRICS
            METRICS.inc(
                "fuguoai_ab_promotion_veto_total",
                labels={"candidate": best, "control": control},
                help_text="A/B 晋升被隐式否决计数(候选桶强负面率过高)",
            )
        except Exception:
            pass
        try:
            self._logger and self._logger.bind(tag=__name__).info(
                f"[AB_VETO] candidate={best} neg_rate={nr_best:.3f} > control={control} {nr_ctrl:.3f}"
                f" (lift={lift:.3f} but vetoed)"
            )
        except Exception:
            pass

    def _promote(self, best, control, means, lift, z) -> None:
        rec = {
            "ts": int(time.time()),
            "control_bucket": control,
            "winner_bucket": best,
            "control_mean": round(means[control], 4),
            "winner_mean": round(means[best], 4),
            "lift": round(lift, 4),
            "z": None if z is None else round(z, 3),
            "min_samples": self.min_samples,
            "margin": self.margin,
            "auto_promote": self.auto_promote,
            "winner_overrides": None,
            "status": "proposed",
        }
        # 取胜出桶的 overrides（来自 ab_test 配置），供人工采纳或 auto 应用
        try:
            from fuguoai_core.utils.ab_test import get_ab_test
            ab = get_ab_test(self._config)
            rec["winner_overrides"] = dict(
                ((ab.buckets.get(best, {}) or {}).get("overrides", {}) or {})
            )
            if self.auto_promote and rec["winner_overrides"]:
                ab.set_promoted_overrides(rec["winner_overrides"])
                rec["status"] = "applied_in_memory"
        except Exception:
            pass

        self.last_promotion = rec
        self._promo_count += 1
        # 重置聚合，开启新一轮实验基线
        with self._lock:
            self._agg = {}

        # 建议产物（best-effort，绝不因写盘失败影响主流程）
        try:
            path = os.path.join(_promo_dir(), f"promote_{rec['ts']}.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(rec, f, ensure_ascii=False, indent=2)
        except Exception:
            pass
        try:
            from fuguoai_core.utils.metrics import METRICS
            METRICS.set_gauge(
                "fuguoai_ab_promotion_lift",
                rec["lift"],
                labels={"winner": best, "control": control},
                help_text="A/B 晋升：胜出桶相对对照桶的复合分提升",
            )
        except Exception:
            pass


_promo_instance = None
_promo_lock = threading.Lock()


def get_ab_promotion(config: Optional[Dict[str, Any]] = None) -> ABPromotion:
    """进程级单例；支持运行时热更新 enabled / 护栏参数。"""
    global _promo_instance
    with _promo_lock:
        if _promo_instance is None:
            _promo_instance = ABPromotion(config)
        else:
            if isinstance(config, dict):
                _promo_instance._config = config
            cfg = (
                ((config or {}).get("ab_test", {}) or {}).get("promotion", {}) or {}
            ) if isinstance(config, dict) else {}
            _promo_instance.enabled = bool(cfg.get("enabled", False))
            _promo_instance.auto_promote = bool(cfg.get("auto_promote", False))
            _promo_instance.min_samples = int(cfg.get("min_samples", 50))
            _promo_instance.margin = float(cfg.get("margin", 0.3))
            _promo_instance.z_threshold = float(cfg.get("z_threshold", 1.96))
            _promo_instance.safety_gate = float(cfg.get("safety_gate", 4.0))
            _promo_instance.max_promotions = int(cfg.get("max_promotions", 1))
            _promo_instance.veto_floor = float(cfg.get("veto_floor", 0.25))
            _promo_instance.veto_margin = float(cfg.get("veto_margin", 0.10))
        return _promo_instance
