"""Add deterministic details to stored legacy charts without recalculating dates."""

from copy import deepcopy

from .constants import BRANCH_ELEMENT, STEM_ELEMENT, STEM_POLARITY
from .schemas import Pillar
from .ten_gods import analyze_pillar_ten_gods

ENRICHMENT_VERSION = "1.0"


def enrich_chart(chart):
    """Return an enriched copy, or the original for absent/invalid legacy charts."""
    if not isinstance(chart, dict) or chart.get("error"):
        return chart
    raw = chart.get("mingpan", chart)
    if not isinstance(raw, dict) or raw.get("error"):
        return chart
    if raw.get("enrichment_version") == ENRICHMENT_VERSION:
        return chart
    try:
        pillars = {
            name: Pillar.from_legacy(raw["four_pillars"][name])
            for name in ("year", "month", "day", "hour")
        }
    except (KeyError, TypeError, ValueError):
        return chart

    day_master = pillars["day"].stem
    counts = {
        group: dict.fromkeys("木火土金水", 0)
        for group in ("visible_stems", "branch_main_qi", "hidden_stems")
    }
    details = {}
    for name, pillar in pillars.items():
        analysis = analyze_pillar_ten_gods(day_master, pillar).model_dump(mode="json")
        details[name] = {
            "stem": pillar.stem,
            "branch": pillar.branch,
            "stem_element": STEM_ELEMENT[pillar.stem],
            "stem_polarity": STEM_POLARITY[pillar.stem],
            "branch_element": BRANCH_ELEMENT[pillar.branch],
            "ten_god": analysis["stem"]["name"],
            "is_day_master": name == "day",
            "hidden_stems": [
                {
                    "stem": item["stem"],
                    "role": item["role"],
                    "element": item["ten_god"]["element"],
                    "polarity": item["ten_god"]["polarity"],
                    "ten_god": item["ten_god"]["name"],
                }
                for item in analysis["hidden_stems"]
            ],
        }
        counts["visible_stems"][STEM_ELEMENT[pillar.stem]] += 1
        counts["branch_main_qi"][BRANCH_ELEMENT[pillar.branch]] += 1
        for item in details[name]["hidden_stems"]:
            counts["hidden_stems"][item["element"]] += 1

    counts["visible_and_branch"] = {
        element: counts["visible_stems"][element] + counts["branch_main_qi"][element]
        for element in "木火土金水"
    }
    result = deepcopy(chart)
    target = result.get("mingpan", result)
    target.update(
        enrichment_version=ENRICHMENT_VERSION,
        day_master=day_master,
        day_master_element=STEM_ELEMENT[day_master],
        day_master_polarity=STEM_POLARITY[day_master],
        pillar_details=details,
        five_elements={
            **counts,
            "method": "unweighted_counts_v1",
            "description": "明干与地支本气各计一次；藏干单独按出现次数统计，不叠加到八字计数。未考虑月令及旺衰权重，不代表强弱或喜忌。",
        },
    )
    return result
