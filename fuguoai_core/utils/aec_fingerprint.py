"""AEC 设备指纹建档（自进化方向①，离线、低风险）。

动机
----
``connection.py`` 里的服务端 AEC 每连接都**冷启动**：``_echo_baseline_rms`` /
``_aec_residual_baseline_rms`` / ``_baseline_ready`` 等收敛量只在本次连接里靠 EMA 慢慢
预热；设备每次重连都要重新积累 ``_aec_eff_streak`` 帧才能把 barge-in 打断闸门打开
（见 ``connection.py`` ``_apply_aec`` 与 ``_update_aec_echo_baseline``）。

本模块把**稳态收敛量**按 ``device_id`` 持久化到 ``data/aec_fingerprints/<device_id>.json``：
- 连接建立（device_id 已知）后**加载**上一轮的画像，立刻把 barge-in 闸门置 ready，
  免去冷启动预热；
- 连接关闭时**保存**当前收敛量（best-effort，失败不影响主流程）。

铁律
----
**绝不改动音频数学**——本模块只读写连接对象的收敛态字段，不碰 ``_apply_aec`` 的
谱减/时延估计逻辑，blast radius 为零。所有读写都在 try/except 内，离线文件损坏只告警。
"""

from __future__ import annotations

import json
import os
import time
from typing import Any, Dict, Optional

try:
    from fuguoai_config.config_loader import get_project_dir
except Exception:  # pragma: no cover - 防御性兜底
    def get_project_dir() -> str:
        # fuguoai_core/utils/aec_fingerprint.py -> 上溯三级到项目根
        return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


_PROFILE_VERSION = 1
_DEFAULT_DIRNAME = "aec_fingerprints"


def _fp_dir(config: Optional[Dict[str, Any]] = None) -> str:
    """指纹目录：配置可覆盖，默认 ``<project>/data/aec_fingerprints``。"""
    override = (config or {}).get("aec_fingerprint_dir")
    if override:
        d = str(override)
    else:
        d = os.path.join(get_project_dir(), "data", _DEFAULT_DIRNAME)
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        pass
    return d


def _fp_path(device_id: str, config: Optional[Dict[str, Any]] = None) -> str:
    # device_id 已 normalize（hex/数字），仍做一次文件名净化防注入
    safe = "".join(c for c in device_id if c.isalnum() or c in ("-", "_"))
    if not safe:
        safe = "unknown"
    return os.path.join(_fp_dir(config), f"{safe}.json")


def enabled(config: Optional[Dict[str, Any]] = None) -> bool:
    """默认开启；配置 ``aec_fingerprint_enabled: false`` 可关。"""
    return bool((config or {}).get("aec_fingerprint_enabled", True))


def extract_from_conn(conn: Any) -> Dict[str, Any]:
    """从连接对象抽取当前稳态 AEC 收敛量（读不到就用默认值）。"""
    g = getattr
    return {
        "version": _PROFILE_VERSION,
        "device_id": g(conn, "device_id", None),
        "updated_at": time.time(),
        "n_samples": int(g(conn, "_aec_eff_streak", 0) or 0),
        "echo_baseline_rms": float(g(conn, "_echo_baseline_rms", 0.0) or 0.0),
        "residual_baseline_rms": float(g(conn, "_aec_residual_baseline_rms", 0.0) or 0.0),
        "baseline_ready": bool(g(conn, "_baseline_ready", False)),
        "eff_streak": int(g(conn, "_aec_eff_streak", 0) or 0),
        "delay_ms": int(g(conn, "_aec_delay_ms", 200) or 200),
        "coherence_avg": float(g(conn, "_aec_coherence_avg", 0.0) or 0.0),
    }


def apply_to_conn(conn: Any, profile: Dict[str, Any]) -> bool:
    """把画像回灌到连接对象。仅覆盖稳态收敛量；不触碰音频管线。

    返回是否真正应用了「已就绪」画像（baseline_ready=True 才有意义）。
    """
    if not profile:
        return False
    try:
        # 仅当历史画像本身已收敛（baseline_ready）才预热闸门，避免用半吊子数据误导 barge-in
        if profile.get("baseline_ready"):
            conn._baseline_ready = True
            conn._echo_baseline_rms = float(profile.get("echo_baseline_rms", 0.0) or 0.0)
            conn._aec_residual_baseline_rms = float(profile.get("residual_baseline_rms", 0.0) or 0.0)
            conn._aec_eff_streak = int(profile.get("eff_streak", 0) or 0)
            conn._aec_delay_ms = int(profile.get("delay_ms", 200) or 200)
            conn._aec_last_delay = conn._aec_delay_ms
            conn._aec_coherence_avg = float(profile.get("coherence_avg", 0.0) or 0.0)
            return True
    except Exception:
        return False
    return False


def load(device_id: str, config: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """加载设备 AEC 画像；不存在/损坏返回 None。"""
    try:
        p = _fp_path(device_id, config)
        if not os.path.isfile(p):
            return None
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict) or data.get("version") != _PROFILE_VERSION:
            return None
        return data
    except Exception:
        return None


def save(device_id: str, profile: Dict[str, Any], config: Optional[Dict[str, Any]] = None) -> bool:
    """原子写设备 AEC 画像；失败返回 False（不影响主流程）。"""
    if not device_id:
        return False
    try:
        p = _fp_path(device_id, config)
        tmp = f"{p}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(profile, f, ensure_ascii=False, indent=2)
        os.replace(tmp, p)
        return True
    except Exception:
        return False
