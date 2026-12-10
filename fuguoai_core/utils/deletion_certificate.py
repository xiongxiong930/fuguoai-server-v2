"""删除证明（Deletion Certificate）——合同验收项「删除证明」的可核查落地。

为什么
------
合同要求：用户提出删除后，乙方应能提供「已删除什么、何时删、谁删的、结果可核查」的
证明。现有 ``memory_erasure_audit`` 只记 append-only 擦除日志，导出里能看到明细，
但**没有一份可对外出具、可离线校验的凭证**。本模块在不动既有删除流程的前提下，
基于擦除审计生成哈希链凭证：

  - 证书只含哈希与计数，不含家庭事实原文 / 向量 / token / IP；
  - 事件按原始顺序做 sha256 链式摘要（canonical JSON，键排序、无多余空格）；
  - 部署方配置 ``FUGUOAI_DELETION_CERT_SECRET``（或 data/.config.yaml 的
    ``Compliance.cert_secret``）后附加 HMAC-SHA256 签名；未配置时签名留空并如实标注
    ``signature=null``，不伪造可信度；
  - ``verify_certificate`` 用当前审计文件重算链与计数，可检出事后篡改/追加导致的数量不符。

当前覆盖范围（如实标注，避免对外夸大）：**家庭记忆擦除审计**
``data/memory_erasure/audit.jsonl``；声纹、设备绑定、角色记忆等其他数据删除尚未纳入本证书。

设计原则：只读、零 token、零外部依赖；审计文件不存在时返回空证书（events=0），
不报错、不阻断任何业务。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
from typing import Any, Dict, List, Optional

from fuguoai_core.utils.memory_erasure_audit import read_audit

_ALGO = "sha256-chain-v1"
_ZERO = "0" * 64


def _canonical(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _secret(secret: Optional[str] = None) -> str:
    if secret:
        return str(secret)
    env = os.environ.get("FUGUOAI_DELETION_CERT_SECRET") or ""
    if env:
        return env
    try:
        from fuguoai_core.utils.config_holder import get_config
        cfg = get_config() or {}
        return str((cfg.get("Compliance", {}) or {}).get("cert_secret") or "")
    except Exception:
        return ""


def chain_events(events: List[Dict[str, Any]]) -> str:
    """按原始顺序计算审计事件哈希链头；空事件返回全零。"""
    prev = _ZERO
    for ev in events:
        prev = _sha(prev + "\n" + _canonical(ev))
    return prev


def build_certificate(device_id: str, limit: int = 100000,
                      secret: Optional[str] = None) -> Dict[str, Any]:
    """基于当前擦除审计生成一份删除证明（只读，不修改审计文件）。"""
    did = str(device_id or "")
    events = read_audit(did, limit=limit)  # 新→旧
    ordered = list(reversed(events))       # 链按原始写入顺序
    actions: Dict[str, int] = {}
    facts_erased = 0
    for ev in ordered:
        a = str(ev.get("action") or "unknown")
        actions[a] = actions.get(a, 0) + 1
        if a in ("delete", "clear"):
            try:
                facts_erased += int(ev.get("count") or 0)
            except Exception:
                pass
    ts = [int(ev.get("ts") or 0) for ev in ordered if ev.get("ts")]
    payload = {
        "version": 1,
        "algorithm": _ALGO,
        "device_id": did,
        "issued_at": int(time.time()),
        "window": {"from": min(ts) if ts else 0, "to": max(ts) if ts else 0},
        "events": len(ordered),
        "facts_erased": facts_erased,
        "actions": actions,
        "chain_head": chain_events(ordered),
        "audit_source": "data/memory_erasure/audit.jsonl",
    }
    payload["cert_id"] = _sha(_canonical(payload))[:24]
    sig_secret = _secret(secret)
    payload["signature"] = (hmac.new(sig_secret.encode("utf-8"),
                                     _canonical(payload).encode("utf-8"),
                                     hashlib.sha256).hexdigest()
                            if sig_secret else None)
    payload["signature_algorithm"] = "hmac-sha256" if sig_secret else None
    return payload


def verify_certificate(cert: Dict[str, Any], device_id: str = "",
                       secret: Optional[str] = None) -> Dict[str, Any]:
    """离线校验凭证：重算哈希链/计数，核对 cert_id 与签名。

    cert_id 剔除 cert_id / signature / signature_algorithm 后重算，避免自指。
    """
    if not isinstance(cert, dict):
        return {"valid": False, "reason": "invalid certificate"}
    did = str(device_id or cert.get("device_id") or "")
    fresh = build_certificate(did, secret=secret)
    core = {k: v for k, v in fresh.items()
            if k not in ("signature", "signature_algorithm", "cert_id")}
    expected_id = _sha(_canonical(core))[:24]

    checks = {
        "algorithm": cert.get("algorithm") == _ALGO,
        "device_id": str(cert.get("device_id") or "") == did,
        "events": int(cert.get("events") or 0) == fresh["events"],
        "facts_erased": int(cert.get("facts_erased") or 0) == fresh["facts_erased"],
        "chain_head": str(cert.get("chain_head") or "") == fresh["chain_head"],
        "cert_id": str(cert.get("cert_id") or "") == expected_id,
    }
    sig_secret = _secret(secret)
    if sig_secret and cert.get("signature"):
        signable = {k: v for k, v in cert.items()
                    if k not in ("signature", "signature_algorithm")}
        expected_sig = hmac.new(sig_secret.encode("utf-8"),
                                _canonical(signable).encode("utf-8"),
                                hashlib.sha256).hexdigest()
        checks["signature"] = hmac.compare_digest(str(cert.get("signature")), expected_sig)
    else:
        checks["signature"] = None  # 未配置密钥：只做链校验，不伪造签名结论

    hard = [v for k, v in checks.items() if k != "signature"]
    valid = all(hard) and (checks["signature"] is not False)
    return {
        "valid": bool(valid),
        "checks": checks,
        "current": {"events": fresh["events"], "chain_head": fresh["chain_head"]},
        "reason": ("ok" if valid else
                   "certificate does not match current erasure audit"),
    }
