"""L1 家庭关系图谱骨架测试：精确建人、事实引用、关系边。"""
import fuguoai_core.utils.family_graph as fg


def test_ensure_person_dedupes_exact_alias_only(tmp_path):
    g = fg.FamilyGraph(str(tmp_path))
    dad = g.ensure_person("dev1", "爸爸", role="family", aliases=["父亲"], external_id="card:dad", source="nfc")
    assert dad["id"].startswith("p_")
    again = g.ensure_person("dev1", "父亲", aliases=["爸爸"], external_id="card:dad")
    assert again["id"] == dad["id"]
    assert "爸爸" in again["aliases"]

    other = g.ensure_person("dev1", "爸爸的朋友")
    assert other["id"] != dad["id"]


def test_fact_links_and_person_lookup(tmp_path):
    g = fg.FamilyGraph(str(tmp_path))
    mom = g.ensure_person("dev2", "妈妈", external_id="voice:mom", source="voiceprint")
    assert g.link_fact("dev2", mom["id"], "fact_1", source="extract") is True
    assert g.link_fact("dev2", "unknown", "fact_2") is False
    assert g.persons_for_fact("dev2", "fact_1") == [mom["id"]]
    assert g.facts_for_person("dev2", mom["id"]) == ["fact_1"]

    graph = g.get_graph("dev2")
    assert graph["persons"][0]["name"] == "妈妈"
    assert graph["facts"][0]["fact_id"] == "fact_1"


def test_relation_is_canonical_and_reversible(tmp_path):
    g = fg.FamilyGraph(str(tmp_path))
    a = g.ensure_person("dev3", "爷爷")
    b = g.ensure_person("dev3", "奶奶")
    assert g.set_relation("dev3", a["id"], b["id"], "spouse", source="manual") is True
    assert g.set_relation("dev3", b["id"], a["id"], "spouse", source="manual") is True
    graph = g.get_graph("dev3")
    assert len(graph["relations"]) == 1
    assert graph["relations"][0]["a"] == min(a["id"], b["id"])
    assert graph["relations"][0]["b"] == max(a["id"], b["id"])
