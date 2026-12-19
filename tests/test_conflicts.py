"""Silent bad writes: every case where the sync must not quietly damage a CRM record."""
import pytest

from signal_scorer import conflicts, db, review
from signal_scorer.hubspot import sync
from signal_scorer.trace import trace
from test_hubspot import hs, seed  # noqa: F401 - hs is a fixture

ONE = (("cribl.io", "Cribl", "A", 80),)


def rescore(conn, tier, score):
    db.save_result(conn, "cribl.io", "score", {"score": score, "tier": tier, "reasons": [f"+{score}: test"],
                                               "provisional": False})


def no_job_board(conn):
    db.log_stage(conn, "r", "cribl.io", "hiring", "ok", None, 1)
    db.save_result(conn, "cribl.io", "hiring", {"ats": None, "roles_by_bucket": None, "evidence": "no board found"})


def set_field(conn, name, **values):
    record = db.get_result(conn, "cribl.io", "enrich")
    record["fields"][name] = {**record["fields"][name], **values}
    db.save_result(conn, "cribl.io", "enrich", record)


@pytest.fixture
def synced(conn, hs, tmp_path):  # noqa: F811
    """Cribl already in HubSpot as A 80, written by us. Returns (fake, run_sync, record id)."""
    fake, client = hs
    seed(conn, ONE)

    def run(dry_run=False):
        return sync(conn, client, dry_run=dry_run, min_tier="DQ", out_dir=tmp_path)
    return fake, run, run()["hubspot_ids"]["cribl.io"]


def test_tier_a_rep_changed_is_kept_and_reviewed(conn, synced):
    fake, run, cid = synced
    fake.edit_in_ui(cid, tier="C")
    rescore(conn, "A", 85)
    report = run()
    assert fake.companies[cid]["tier"] == "C"              # the rep's value stays
    assert fake.companies[cid]["signal_score"] == "85"     # fields nobody edited still update
    assert report["conflicts"]["cribl.io"][0]["field"] == "tier"
    row = next(r for r in review.build_queue(conn, 0.7) if r["field"] == "tier")
    assert row["value"] == "A" and row["why"] == "crm_conflict: HubSpot has C"


def test_rep_edit_survives_every_later_sync_until_cleared(conn, synced):
    fake, run, cid = synced
    fake.edit_in_ui(cid, tier="C")
    run(), run()
    assert fake.companies[cid]["tier"] == "C"
    fake.edit_in_ui(cid, tier="")  # the documented way to accept our value
    run()
    assert fake.companies[cid]["tier"] == "A" and db.get_review_items(conn) == []


def test_tier_already_on_an_adopted_record_is_kept(conn, hs, tmp_path):  # noqa: F811
    fake, client = hs
    seed(conn, ONE)
    cid = fake.add_company(domain="cribl.io", tier="B")
    report = sync(conn, client, dry_run=False, min_tier="DQ", out_dir=tmp_path)
    assert fake.companies[cid]["tier"] == "B" and report["adopted"] == 1
    assert report["conflicts"]["cribl.io"][0]["crm"] == "B"


def test_no_history_counts_as_someone_elses_value():
    assert conflicts.edited_by_someone_else("tier", {})
    assert not conflicts.edited_by_someone_else("tier", {"tier": [{"sourceType": "INTEGRATION"}]})


def test_downgrade_is_held_when_a_source_found_nothing(conn, synced):
    fake, run, cid = synced
    before = dict(fake.companies[cid])
    no_job_board(conn)
    rescore(conn, "C", 30)
    report = run()
    assert report["held"] == ["cribl.io"] and report["updated"] == 0
    assert fake.companies[cid] == before  # nothing written at all, not even the date
    assert "missing hiring" in report["conflicts"]["cribl.io"][0]["note"]


def test_downgrade_with_every_source_present_is_written(conn, synced):
    fake, run, cid = synced
    rescore(conn, "C", 30)
    assert run()["held"] == [] and fake.companies[cid]["tier"] == "C"


def test_disqualification_is_not_held(conn, synced):
    fake, run, cid = synced
    no_job_board(conn)
    rescore(conn, "DQ", 0)
    assert run()["held"] == [] and fake.companies[cid]["tier"] == "DQ"


def test_dry_run_reports_conflicts_without_recording_them(conn, synced):
    fake, run, cid = synced
    fake.edit_in_ui(cid, tier="C")
    assert "cribl.io" in run(dry_run=True)["conflicts"]
    assert db.get_review_items(conn) == []


def test_failed_source_and_unsure_field_are_written_next_to_the_score(conn, synced):
    fake, run, cid = synced
    db.log_stage(conn, "r", "cribl.io", "homepage", "failed", "HTTP 403", 1)
    set_field(conn, "industry", value="data_ai", confidence=0.6)
    set_field(conn, "employee_band", value=None, confidence=0.0)
    run()
    reasons = fake.companies[cid]["score_reasons"]
    assert "homepage: failed: HTTP 403 (no data)" in reasons
    assert "industry: data_ai is a low-confidence guess (0.60)" in reasons
    assert "employee_band: unknown" in reasons


def test_failed_refresh_says_how_old_the_data_is(conn):
    seed(conn, ONE)
    db.save_result(conn, "cribl.io", "homepage", {"title": "Cribl"})
    conn.execute("UPDATE results SET updated_at = '2026-11-13T10:00:00+00:00' WHERE stage = 'homepage'")
    db.log_stage(conn, "r", "cribl.io", "homepage", "failed", "timeout", 1)
    assert "homepage: failed: timeout (using data from 2026-11-13)" in conflicts.caveats(conn, "cribl.io", 0.7)


@pytest.mark.parametrize("headcount,band", [("10", "1-10"), ("11", "11-50"), ("200", "51-200"), ("1000", "201-1000"),
                                            ("1001", "1000+"), ("0", None), ("", None), (None, None)])
def test_crm_headcount_to_band(headcount, band):
    assert conflicts.band_for(headcount) == band


def test_headcount_disagreement_goes_to_review(conn, synced):
    fake, run, cid = synced
    set_field(conn, "employee_band", value="51-200")
    fake.edit_in_ui(cid, numberofemployees="5000")
    c = run()["conflicts"]["cribl.io"][0]
    assert (c["ours"], c["crm"]) == ("51-200", "1000+")
    assert fake.companies[cid]["numberofemployees"] == "5000"


def test_every_write_records_before_and_after(conn, synced):
    _, run, cid = synced
    rescore(conn, "B", 60)
    run()
    write = db.latest_crm_write(conn, "cribl.io")
    assert write["hubspot_id"] == cid and write["changes"]["tier"] == ["A", "B"]
    assert "ss_domain_key" not in write["changes"]  # unchanged values aren't listed


def test_rerun_with_no_changes_keeps_the_last_real_write(conn, synced):
    fake, run, cid = synced
    rescore(conn, "B", 60)
    run()
    stamp = fake.companies[cid]["last_enriched_at"]
    fake.companies[cid]["last_enriched_at"] = stamp.replace(".000Z", "Z")  # how HubSpot really returns it
    run()
    assert db.latest_crm_write(conn, "cribl.io")["changes"]["tier"] == ["A", "B"]


def test_trace_shows_the_miss_the_unsure_field_and_the_conflict(conn, synced):
    fake, run, cid = synced
    no_job_board(conn)
    db.log_stage(conn, "r", "cribl.io", "homepage", "failed", "HTTP 403", 1)
    set_field(conn, "industry", value="data_ai", confidence=0.6)
    fake.edit_in_ui(cid, tier="C")
    run()
    text = "\n".join(trace(conn, "cribl.io", 0.7))
    for expected in ("[failed ] homepage", "why: HTTP 403", "UNSURE, sent to review", f"record {cid}",
                     "CONFLICT tier: ours A | CRM C", "left alone (CRM already had a value): domain, name, tier"):
        assert expected in text, text


def test_trace_of_an_unknown_domain_explains_itself(conn):
    assert "hasn't been scored yet" in trace(conn, "nope.com", 0.7)[0]
