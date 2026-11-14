"""Scoring is a pure function of (enriched record, icp.yaml): easy to test exhaustively."""
import copy

import pytest

from signal_scorer.scoring import load_icp, max_points, score

ICP = load_icp()


def field(value, source="llm", confidence=0.9):
    return {"value": value, "confidence": confidence if value is not None else 0.0,
            "evidence": "quote" if value is not None else None, "source": source if value is not None else None,
            "tried": []}


def record(domain="acme.com", industry="developer_tools", band=None, bm="B2B",
           buckets=None, open_roles=None, job_tools=None, homepage_tools=None, ats="greenhouse"):
    return {
        "domain": domain, "company_name": None,
        "fields": {"industry": field(industry), "employee_band": field(band),
                   "business_model": field(bm), "description": field("desc")},
        "signals": {"ats": ats, "hiring_confidence": 0.85, "open_roles": open_roles,
                    "roles_by_bucket": buckets, "job_tool_mentions": job_tools or {},
                    "homepage_tools": homepage_tools},
    }


IDEAL = record(band="201-1000", buckets={"sales": 6, "revops": 1, "marketing": 2, "engineering": 10, "other": 3},
               open_roles=22, job_tools={"Salesforce": 4, "Outreach": 1})


def points_from(reasons):
    return sum(int(r.split(":")[0]) for r in reasons if r.startswith("+"))


def test_icp_points_add_up_to_100():
    assert max_points(ICP) == 100


def test_ideal_account_gets_full_marks_with_a_reason_per_point():
    s = score(IDEAL, ICP)
    assert (s["score"], s["tier"], s["provisional"]) == (100, "A", False)
    assert points_from(s["reasons"]) == s["score"]
    assert "+15: hiring 9 GTM role(s) (6 sales, 1 RevOps, 2 marketing) on greenhouse" in s["reasons"]
    assert "+10: uses Salesforce" in s["reasons"]


@pytest.mark.parametrize("change, dq_text", [
    ({"bm": "B2C"}, "business model is B2C"),
    ({"band": "1-10"}, "1-10 employees"),
    ({"domain": "gong.io"}, "gong.io is a listed competitor"),
])
def test_disqualifiers(change, dq_text):
    s = score(record(**{**dict(band="201-1000"), **change}), ICP)
    assert (s["tier"], s["score"]) == ("DQ", 0)
    assert dq_text in s["reasons"][0]


NO_GTM = {"sales": 0, "revops": 0, "marketing": 0, "engineering": 12, "other": 1}


def test_points_without_a_buying_signal_cannot_reach_a():
    """Regression: 20+10+25+10+5 = 70 made this A by points alone. Rubric says B."""
    rec = copy.deepcopy(IDEAL)
    rec["signals"]["roles_by_bucket"] = NO_GTM
    s = score(rec, ICP)
    assert s["score"] == 70 and s["tier"] == "B"
    assert s["reasons"][-1] == "tier capped at B (points alone give A): no open GTM roles"


def test_wrong_size_with_strong_hiring_is_b():
    rec = copy.deepcopy(IDEAL)
    rec["fields"]["employee_band"] = field("1000+")
    s = score(rec, ICP)
    assert s["score"] >= 70 and s["tier"] == "B"


def test_large_company_without_gtm_hiring_is_c():
    """Rubric: misses two of the A criteria -> C."""
    rec = record(band="1000+", buckets=NO_GTM, job_tools={"Salesforce": 3, "ZoomInfo": 1})
    s = score(rec, ICP)
    assert s["tier"] == "C" and s["score"] >= 45  # capped, not just low


def test_not_software_is_at_most_c():
    rec = copy.deepcopy(IDEAL)
    rec["fields"]["industry"] = field("hardware_devices")
    assert score(rec, ICP)["tier"] == "C"


def test_unknowns_earn_nothing_and_mark_score_provisional():
    rec = record(bm=None, industry=None, buckets=None, ats=None)
    s = score(rec, ICP)
    assert s["score"] == 0 and s["provisional"]
    assert set(s["unknown"]) == {"business_model", "industry", "hiring", "employee_band"}


def test_unknown_must_haves_do_not_cap_the_tier():
    """Regression: a bot-blocked homepage left business model and industry unknown, and the
    cap turned 'unknown' into 'no B2B, no software' -> C. Unknown must stay unknown."""
    rec = record(bm=None, industry=None, open_roles=30, job_tools={"Salesforce": 2},
                 buckets={"sales": 13, "revops": 0, "marketing": 0})
    s = score(rec, ICP)
    assert s["tier"] == "B" and s["provisional"]
    assert not any("capped" in r for r in s["reasons"])


def test_size_proxy_only_when_headcount_unknown_and_says_so():
    mid = score(record(open_roles=40, buckets={"sales": 0}), ICP)
    assert "+12: size proxy: 40 open roles suggests mid-size (headcount unknown)" in mid["reasons"]
    assert "employee_band" in mid["unknown"]
    big = score(record(open_roles=109, buckets={"sales": 0}), ICP)
    assert not any("proxy" in r for r in big["reasons"])
    known = score(record(band="51-200", open_roles=40, buckets={"sales": 0}), ICP)
    assert not any("proxy" in r for r in known["reasons"]) and "+25: 51-200 employees (llm, conf 0.90)" in known["reasons"]


def test_tools_detected_on_homepage_count_too():
    s = score(record(homepage_tools=["HubSpot", "Google Tag Manager", "6sense"]), ICP)
    assert "+10: uses HubSpot" in s["reasons"]
    assert "+5: already buys GTM tools: 6sense" in s["reasons"]


def test_deterministic():
    assert score(copy.deepcopy(IDEAL), ICP) == score(copy.deepcopy(IDEAL), ICP)


def test_human_source_shows_in_reason():
    rec = copy.deepcopy(IDEAL)
    rec["fields"]["business_model"] = field("B2B", source="human", confidence=1.0)
    assert "+20: B2B business model (human, conf 1.00)" in score(rec, ICP)["reasons"]
