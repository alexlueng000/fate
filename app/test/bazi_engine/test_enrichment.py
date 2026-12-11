from copy import deepcopy

import pytest

from app.bazi_engine.enrichment import enrich_chart


def legacy_chart():
    return {"mingpan": {
        "four_pillars": {"year": ["庚", "丑"], "month": ["丙", "寅"],
                         "day": ["甲", "子"], "hour": ["丁", "卯"]},
        "dayun": [], "solar_date": "2000-01-01 12:00:00",
    }}


def test_enrichment_preserves_legacy_data_and_is_idempotent():
    original = legacy_chart()
    before = deepcopy(original)
    result = enrich_chart(original)
    assert original == before
    for key, value in before["mingpan"].items():
        assert result["mingpan"][key] == value
    assert enrich_chart(result) is result


def test_day_master_and_hidden_ten_gods():
    result = enrich_chart(legacy_chart())["mingpan"]
    assert (result["day_master"], result["day_master_element"],
            result["day_master_polarity"]) == ("甲", "木", "阳")
    year = result["pillar_details"]["year"]
    assert year["ten_god"] == "七杀"
    assert [(x["stem"], x["role"], x["ten_god"]) for x in year["hidden_stems"]] == [
        ("己", "本气", "正财"), ("癸", "中气", "正印"), ("辛", "余气", "正官")]
    assert result["pillar_details"]["day"]["is_day_master"] is True


def test_element_counts_do_not_double_count_hidden_stems():
    counts = enrich_chart(legacy_chart())["mingpan"]["five_elements"]
    assert counts["visible_stems"] == dict(木=1, 火=2, 土=0, 金=1, 水=0)
    assert counts["branch_main_qi"] == dict(木=2, 火=0, 土=1, 金=0, 水=1)
    assert counts["hidden_stems"] == dict(木=2, 火=1, 土=2, 金=1, 水=2)
    assert sum(counts["visible_and_branch"].values()) == 8


@pytest.mark.parametrize("chart", [None, {}, {"error": "failed"},
    {"mingpan": None}, {"four_pillars": {"day": ["甲", "子"]}}])
def test_invalid_charts_are_left_untouched(chart):
    assert enrich_chart(chart) is chart


def test_unwrapped_and_mapping_pillars():
    chart = legacy_chart()["mingpan"]
    chart["four_pillars"]["day"] = {"stem": "甲", "branch": "子"}
    assert enrich_chart(chart)["day_master"] == "甲"
