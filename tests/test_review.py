"""Review queue and the correction round trip: a correction overrides the model on reruns."""
import asyncio
from types import SimpleNamespace

import pytest

from signal_scorer import db, review
from signal_scorer.pipeline import STAGES, run_pipeline


def seed(conn, settings, domain="cribl.io", industry=("data_ai", 0.6), bm=("B2B", 0.95)):
    """Store a research result as if the LLM had run, then run enrich + score for real."""
    def f(value, conf):
        return {"value": value, "confidence": conf, "evidence": "quote", "outcome": "ok", "model_value": value}
    db.upsert_accounts(conn, [SimpleNamespace(domain=domain, company_name="Cribl")])
    db.save_result(conn, domain, "research", {"fields": {
        "industry": f(*industry), "business_model": f(*bm), "description": f("Telemetry pipeline.", 0.9),
        "employee_band": {"value": None, "confidence": 0.0, "evidence": None, "outcome": "abstained", "model_value": None},
    }})
    db.save_result(conn, domain, "hiring", {"ats": "greenhouse", "confidence": 0.85, "total_roles": 77,
                                            "roles_by_bucket": {"sales": 37, "revops": 0, "marketing": 0},
                                            "tool_mentions": {"Salesforce": 7}})
    rerun(conn, settings, domain)


def rerun(conn, settings, domain):
    accounts = db.load_accounts(conn, [domain])
    asyncio.run(run_pipeline(conn, settings, accounts, llm=None,
                             stages=[s for s in STAGES if s.name in ("enrich", "score")]))


def test_queue_holds_low_confidence_and_empty_fields(conn, settings):
    seed(conn, settings)
    rows = review.build_queue(conn, threshold=0.7)
    assert {(r["field"], r["why"]) for r in rows} == {
        ("industry", "confidence 0.60 < 0.7"),
        ("employee_band", "no value (llm: abstained)"),
    }
    assert rows[0]["tier"] is not None  # scored, so the queue can be sorted by value


def test_queue_puts_better_accounts_first(conn, settings):
    seed(conn, settings, domain="weak.com", bm=("B2C", 0.95))   # DQ
    seed(conn, settings, domain="strong.com")
    domains = [r["domain"] for r in review.build_queue(conn, threshold=0.7)]
    assert domains.index("strong.com") < domains.index("weak.com")


def test_correction_wins_over_model_on_rerun_and_leaves_queue(conn, settings):
    seed(conn, settings)
    review.save_override(conn, "cribl.io", "industry", "developer_tools", "observability buyers")
    rerun(conn, settings, "cribl.io")
    f = db.get_result(conn, "cribl.io", "enrich")["fields"]["industry"]
    assert (f["value"], f["source"], f["confidence"]) == ("developer_tools", "human", 1.0)
    assert ("cribl.io", "industry") not in {(r["domain"], r["field"]) for r in review.build_queue(conn, 0.7)}
    # the model's own answer is still on record for the eval
    assert db.get_result(conn, "cribl.io", "research")["fields"]["industry"]["model_value"] == "data_ai"


def test_correction_changes_the_score(conn, settings):
    seed(conn, settings)
    before = db.get_result(conn, "cribl.io", "score")
    review.save_override(conn, "cribl.io", "employee_band", "201-1000", "LinkedIn: 501-1,000")
    rerun(conn, settings, "cribl.io")
    after = db.get_result(conn, "cribl.io", "score")
    assert after["score"] > before["score"]
    assert "+25: 201-1000 employees (human, conf 1.00)" in after["reasons"]


def test_correcting_again_replaces_the_first_correction(conn, settings):
    seed(conn, settings)
    review.save_override(conn, "cribl.io", "industry", "security", "")
    review.save_override(conn, "cribl.io", "industry", "developer_tools", "second look")
    assert db.get_overrides(conn, "cribl.io")["industry"] == {"value": "developer_tools", "note": "second look"}


@pytest.mark.parametrize("field, value", [("industry", "devtools"), ("employee_band", "1-10 "),
                                          ("business_model", "b2b"), ("tier", "A")])
def test_corrections_must_use_the_fixed_values(field, value):
    with pytest.raises(ValueError):
        review.check_value(field, value)


def test_free_text_description_is_allowed():
    assert review.check_value("description", "Anything goes") == "Anything goes"
