"""体检工具：卡位A/B/C 可见性 + 只读不写。"""
import json
import os

import tools.self_evolution_health as h


def test_l5_counts_reads_audit_and_action_events(tmp_path):
    sb = os.path.join(str(tmp_path), "data", "self_evolution_sandbox")
    am = os.path.join(str(tmp_path), "data", "action_memory")
    os.makedirs(sb, exist_ok=True)
    os.makedirs(am, exist_ok=True)
    with open(os.path.join(sb, "audit.jsonl"), "w", encoding="utf-8") as f:
        f.write(json.dumps({"action": "proposed"}) + "\n")
        f.write(json.dumps({"action": "rollback"}) + "\n")
    with open(os.path.join(am, "events.jsonl"), "w", encoding="utf-8") as f:
        for ev in ("emitted", "emitted", "responded"):
            f.write(json.dumps({"event": ev}) + "\n")
    c = h.l5_counts(str(tmp_path))
    assert c["sandbox_audit"] == 2 and c["sandbox_proposals"] == 1
    assert c["action_events"] == 3 and c["action_emitted"] == 2 and c["action_responded"] == 1


def test_build_report_includes_l5_capabilities(tmp_path):
    # 模拟真实部署布局：模块文件在，无 config.yaml（全默认关）
    udir = os.path.join(str(tmp_path), "fuguoai_core", "utils")
    os.makedirs(udir, exist_ok=True)
    for name in ("self_evolution_sandbox.py", "action_memory.py",
                 "implicit_feedback.py", "global_experience.py", "correction_loop.py",
                 "family_rag.py", "ab_promotion.py"):
        open(os.path.join(udir, name), "w").close()
    caps = h.build_report(str(tmp_path), "http://127.0.0.1:1")["capabilities"]
    by_name = {c["name"]: c for c in caps}
    assert "记忆可信层" in by_name
    assert "L5 自演化沙盒" in by_name
    assert "行动→记忆回写" in by_name
    assert by_name["L5 自演化沙盒"]["verdict"] == "intentionally_off"
    assert by_name["行动→记忆回写"]["verdict"] == "off"
