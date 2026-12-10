"""删除证明（合同验收项）哈希链 / 签名 / 篡改检出测试。"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fuguoai_core.utils import deletion_certificate as dc  # noqa: E402
from fuguoai_core.utils import memory_erasure_audit as ma  # noqa: E402


def _use_tmp_audit(monkeypatch, tmp_path):
    p = tmp_path / "audit.jsonl"
    monkeypatch.setattr(ma, "_audit_path", lambda: str(p))
    monkeypatch.delenv("FUGUOAI_DELETION_CERT_SECRET", raising=False)
    return p


def test_empty_certificate_unsigned_by_default(monkeypatch, tmp_path):
    _use_tmp_audit(monkeypatch, tmp_path)
    cert = dc.build_certificate("dev-1")
    assert cert["events"] == 0
    assert cert["facts_erased"] == 0
    assert cert["chain_head"] == "0" * 64
    assert cert["signature"] is None          # 未配密钥不伪造签名
    assert cert["signature_algorithm"] is None
    assert dc.verify_certificate(cert, "dev-1")["valid"] is True


def _seed_events(p):
    rows = [
        {"ts": 100, "action": "clear", "device_id": "dev-1", "operator": "u1",
         "count": 3, "facts": [{"id": "f1", "content": "隐私原文A"}]},
        {"ts": 200, "action": "cascade_clear", "device_id": "dev-1", "operator": "u1",
         "count": 5, "facts": [{"id": "sidecar"}]},
        {"ts": 300, "action": "delete", "device_id": "dev-1", "operator": "u1",
         "count": 1, "facts": [{"id": "f2", "content": "隐私原文B"}]},
    ]
    p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                 encoding="utf-8")
    return rows


def test_certificate_counts_and_privacy(monkeypatch, tmp_path):
    p = _use_tmp_audit(monkeypatch, tmp_path)
    _seed_events(p)
    cert = dc.build_certificate("dev-1", secret="")
    assert cert["events"] == 3
    assert cert["facts_erased"] == 4          # cascade_clear 的副本数不计入
    assert cert["actions"] == {"clear": 1, "cascade_clear": 1, "delete": 1}
    assert cert["window"] == {"from": 100, "to": 300}
    # 证书不得携带事实原文
    assert "隐私原文" not in json.dumps(cert, ensure_ascii=False)
    assert dc.verify_certificate(cert, "dev-1")["valid"] is True


def test_tamper_detection(monkeypatch, tmp_path):
    p = _use_tmp_audit(monkeypatch, tmp_path)
    _seed_events(p)
    cert = dc.build_certificate("dev-1")
    # 事后追加一条擦除记录 → 链头与计数都变
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": 400, "action": "delete", "device_id": "dev-1",
                            "count": 1, "facts": []}, ensure_ascii=False) + "\n")
    res = dc.verify_certificate(cert, "dev-1")
    assert res["valid"] is False
    assert res["checks"]["events"] is False
    assert res["checks"]["chain_head"] is False


def test_hmac_signature(monkeypatch, tmp_path):
    p = _use_tmp_audit(monkeypatch, tmp_path)
    _seed_events(p)
    cert = dc.build_certificate("dev-1", secret="s3cr3t")
    assert cert["signature"] and cert["signature_algorithm"] == "hmac-sha256"
    assert dc.verify_certificate(cert, "dev-1", secret="s3cr3t")["checks"]["signature"] is True
    bad = dc.verify_certificate(cert, "dev-1", secret="wrong")
    assert bad["valid"] is False
    assert bad["checks"]["signature"] is False
    # 无密钥时只验链，不伪造签名结论
    no_sig = dc.verify_certificate(cert, "dev-1")
    assert no_sig["checks"]["signature"] is None
    assert no_sig["valid"] is True


def test_api_wiring_anchor():
    root = Path(__file__).resolve().parents[1]
    src = (root / "fuguoai_core" / "api" / "family_knowledge_routes.py").read_text(encoding="utf-8")
    assert "/deletion-certificate" in src
    assert "handle_deletion_certificate" in src
    assert "handle_verify_deletion_certificate" in src
