"""Evaluation math and bookkeeping, on synthetic accounts and synthetic labels only.
(The real labels are the user's; tests never read or write them.)"""
import csv
from types import SimpleNamespace

import pytest

from signal_scorer import db, evaluate as ev
from signal_scorer.review import save_override


def test_wilson_known_values():
    lo, hi = ev.wilson(5, 10)
    assert (round(lo, 4), round(hi, 4)) == (0.2366, 0.7634)
    lo, hi = ev.wilson(0, 10)
    assert lo == 0.0 and round(hi, 4) == 0.2775          # never below 0, unlike p +/- 1.96 SE
    lo, hi = ev.wilson(84, 84)
    assert hi == pytest.approx(1.0) and 0.95 < lo < 0.96
    assert ev.wilson(0, 0) is None


def test_wide_interval_at_n_84():
    lo, hi = ev.wilson(63, 84)                           # 75% accuracy on 84 labels
    assert hi - lo > 0.17                                 # roughly 65% to 83%


def write_labels(path, rows):
    cols = ["domain", "industry", "employee_band", "business_model", "ats", "tier", "notes"]
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for r in rows:
            w.writerow({c: r.get(c, "") for c in cols})


@pytest.mark.parametrize("row, problem", [
    ({"domain": "a-test.com", "employee_band": "10-Jan"}, "employee_band='10-Jan'"),   # Excel ate "1-10"
    ({"domain": "a-test.com", "industry": "devtools"}, "industry='devtools'"),
    ({"domain": "cribl.io", "tier": "A"}, "cribl.io is in the dev set"),
])
def test_bad_labels_are_rejected(tmp_path, row, problem):
    p = tmp_path / "labels.csv"
    write_labels(p, [row])
    with pytest.raises(ValueError, match=problem.replace("(", r"\(")):
        ev.load_labels(p)


def research_field(value, outcome="ok", model_value=None):
    return {"value": value if outcome == "ok" else None, "confidence": 0.9 if outcome == "ok" else 0.0,
            "evidence": "q", "outcome": outcome, "model_value": model_value if model_value is not None else value}


def add_account(conn, domain, industry, band, bm, ats="greenhouse", gtm=6, roles=20, cost=0.03):
    db.upsert_accounts(conn, [SimpleNamespace(domain=domain, company_name=None)])
    db.save_result(conn, domain, "research", {"fields": {
        "industry": industry, "employee_band": band, "business_model": bm,
        "description": research_field("desc")}, "cost_usd": cost})
    db.save_result(conn, domain, "hiring", {"ats": ats, "confidence": 0.85, "total_roles": roles if ats else None,
                                            "roles_by_bucket": {"sales": gtm, "revops": 0, "marketing": 0} if ats else None,
                                            "tool_mentions": {}})
    db.save_result(conn, domain, "enrich", {"placeholder": True})  # marks the account as run


@pytest.fixture
def scenario(conn, tmp_path):
    add_account(conn, "one-test.com", research_field("developer_tools"), research_field(None, "abstained"),
                research_field("B2B"))
    add_account(conn, "two-test.com", research_field("data_ai"),                        # wrong industry
                research_field(None, "evidence_not_found", model_value="51-200"),     # check nulled a right answer
                research_field("B2B"), ats=None)
    add_account(conn, "three-test.com", research_field(None, "missing_evidence", model_value="security"),
                research_field(None, "abstained"), research_field("B2C"))
    labels = tmp_path / "labels.csv"
    write_labels(labels, [
        {"domain": "one-test.com", "industry": "developer_tools", "employee_band": "201-1000",
         "business_model": "B2B", "ats": "greenhouse", "tier": "A"},
        {"domain": "two-test.com", "industry": "developer_tools", "employee_band": "51-200",
         "business_model": "B2B", "ats": "none", "tier": "B"},
        {"domain": "three-test.com", "industry": "fintech", "business_model": "B2C", "ats": "lever", "tier": "DQ"},
        {"domain": "never-run-test.com", "industry": "education"},
    ])
    return conn, labels


def test_field_metrics_and_null_reasons(scenario):
    conn, labels = scenario
    m = ev.evaluate(conn, ev.load_labels(labels))
    ind = m["fields"]["industry"]
    assert ind["labeled"] == 4
    assert (ind["accuracy"]["k"], ind["accuracy"]["n"]) == (1, 4)
    assert (ind["accuracy_when_answered"]["k"], ind["accuracy_when_answered"]["n"]) == (1, 2)
    assert ind["null_reasons"] == {"missing_evidence": 1, "not_run": 1}
    assert ind["check"] == {"nulled": 1, "model_was_right": 0}          # discarded "security" was wrong
    band = m["fields"]["employee_band"]
    assert band["null_reasons"] == {"abstained": 1, "evidence_not_found": 1}
    assert band["check"] == {"nulled": 1, "model_was_right": 1}         # discarded "51-200" was right
    assert m["not_run"] == ["never-run-test.com"]


def test_ats_not_found_rate(scenario):
    conn, labels = scenario
    a = ev.evaluate(conn, ev.load_labels(labels))["fields"]["ats"]
    assert (a["not_found_rate"]["k"], a["not_found_rate"]["n"]) == (1, 3)
    assert a["not_found_labeled_none"] == 1


def test_confusion_matrices(scenario):
    conn, labels = scenario
    m = ev.evaluate(conn, ev.load_labels(labels))
    band = m["fields"]["employee_band"]["confusion"]["cells"]
    assert band["201-1000"]["null"] == 1 and band["51-200"]["null"] == 1
    tier = m["fields"]["tier"]["confusion"]["cells"]
    assert tier["DQ"]["DQ"] == 1                                         # B2C -> disqualified
    assert sum(sum(row.values()) for row in tier.values()) == 3


def test_review_corrections_do_not_count(scenario):
    """Measure the machine, not the machine plus my fixes."""
    conn, labels = scenario
    before = ev.evaluate(conn, ev.load_labels(labels))["fields"]["industry"]["accuracy"]["k"]
    save_override(conn, "two-test.com", "industry", "developer_tools", "fixed by hand")
    save_override(conn, "three-test.com", "industry", "fintech", "fixed by hand")
    after = ev.evaluate(conn, ev.load_labels(labels))["fields"]["industry"]["accuracy"]["k"]
    assert before == after == 1


def test_report_has_intervals_and_warns_about_width(scenario, tmp_path):
    conn, labels = scenario
    ev.run(conn, labels, tmp_path / "r.md")
    text = (tmp_path / "r.md").read_text(encoding="utf-8")
    assert "95% CI" in text and "Read the intervals before the point estimates" in text
    assert "Confusion matrix: tier" in text and "Confusion matrix: employee_band" in text
    assert "without review corrections" in text


def test_blank_labels_report_pending(conn, tmp_path):
    labels = tmp_path / "labels.csv"
    write_labels(labels, [{"domain": "one-test.com"}, {"domain": "two-test.com"}])
    summary = ev.run(conn, labels, tmp_path / "r.md")
    assert summary.startswith("Pending labels")
    assert "**Pending labels.**" in (tmp_path / "r.md").read_text(encoding="utf-8")


def test_the_real_label_file_is_still_blank_or_valid():
    """Guards the real file without reading any results: just parses it."""
    ev.load_labels(ev.LABELS)


def test_ats_slice_metrics(conn, tmp_path):
    db.save_result(conn, "s1-test.com", "hiring", {"ats": "ashby"})
    db.save_result(conn, "s2-test.com", "hiring", {"ats": None})
    db.save_result(conn, "s3-test.com", "hiring", {"ats": "greenhouse"})
    p = tmp_path / "slice.csv"
    p.write_text("domain,ats,notes\ns1-test.com,ashby,\ns2-test.com,none,\ns3-test.com,lever,\ns4-test.com,,\n",
                 encoding="utf-8")
    m = ev.slice_metrics(conn, ev.load_labels(p))
    assert m["labeled"] == 3 and (m["accuracy"]["k"], m["accuracy"]["n"]) == (1, 3)
    assert m["not_found_labeled_none"] == 1
    assert m["confusion"]["cells"]["lever"]["greenhouse"] == 1


def test_report_includes_slice_section(conn, tmp_path):
    labels, slice_ = tmp_path / "l.csv", tmp_path / "s.csv"
    write_labels(labels, [{"domain": "one-test.com"}])
    slice_.write_text("domain,ats,notes\ns1-test.com,,\n", encoding="utf-8")
    summary = ev.run(conn, labels, tmp_path / "r.md", slice_path=slice_)
    assert "ATS slice: pending labels" in summary
    assert "ATS detection on the random slice" in (tmp_path / "r.md").read_text(encoding="utf-8")
