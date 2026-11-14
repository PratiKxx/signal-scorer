"""The held-out test set stays hidden from display commands and is never synced, and
--max-spend overrides the cap for one run only."""
from types import SimpleNamespace

from typer.testing import CliRunner

from signal_scorer import cli, db, heldout
from signal_scorer.hubspot import build_inputs

runner = CliRunner()
TEST_DOMAIN = sorted(heldout.test_set_domains())[0]   # any held-out domain (from the label file's domain column)
DEV_DOMAIN = "cribl.io"


def seed(conn):
    sure = {"value": "x", "confidence": 1.0, "evidence": "q", "source": "llm", "tried": []}
    db.start_run(conn, "r1")
    for d in (TEST_DOMAIN, DEV_DOMAIN):
        db.upsert_accounts(conn, [SimpleNamespace(domain=d, company_name=None)])
        db.save_result(conn, d, "enrich", {"domain": d, "company_name": None, "fields": {
            f: sure for f in ("industry", "employee_band", "business_model", "description")}, "signals": {}})
        db.save_result(conn, d, "score", {"score": 50, "tier": "B", "reasons": ["+50: test"],
                                           "provisional": False, "unknown": []})
        db.save_result(conn, d, "research", {"model": "m", "fields": {f: {"outcome": "ok"} for f in
                       ("industry", "employee_band", "business_model", "description")},
                       "cost_usd": 0.03, "usage": {"input_tokens": 1, "output_tokens": 1},
                       "homepage_text_truncated": False})
        db.log_stage(conn, "r1", d, "homepage", "failed", "boom", 1)


def use_db(tmp_path, monkeypatch):
    path = tmp_path / "t.db"
    monkeypatch.setenv("SIGNAL_SCORER_DB", str(path))
    conn = db.connect(path)
    seed(conn)
    return conn


def test_held_out_sets_are_84_test_plus_30_slice_and_disjoint():
    test, slice_ = heldout._domains(heldout.LABELS), heldout._domains(heldout.ATS_SLICE)
    assert (len(test), len(slice_)) == (84, 30) and not test & slice_
    assert heldout.test_set_domains() == test | slice_ and DEV_DOMAIN not in heldout.test_set_domains()


def test_ats_slice_template_is_blind():
    import csv
    with heldout.ATS_SLICE.open(newline="", encoding="utf-8-sig") as f:
        assert next(csv.reader(f)) == ["domain", "ats", "notes"]


def test_unknown_stage_name_is_rejected():
    r = runner.invoke(cli.app, ["run", "--stages", "homepage,typo"])
    assert r.exit_code == 1 and "Unknown stage" in r.output


def test_display_commands_hide_the_test_set(tmp_path, monkeypatch):
    use_db(tmp_path, monkeypatch)
    for args in (["scores"], ["review", "list"], ["status", "r1"], ["llm-report"]):
        out = runner.invoke(cli.app, args).output
        assert TEST_DOMAIN not in out, f"{args} leaked a held-out domain"
    assert "Accounts researched: 1 " in runner.invoke(cli.app, ["llm-report"]).output
    assert "1 held-out test account(s)" in runner.invoke(cli.app, ["status", "r1"]).output


def test_show_refuses_test_domains_until_asked(tmp_path, monkeypatch):
    use_db(tmp_path, monkeypatch)
    refused = runner.invoke(cli.app, ["show", TEST_DOMAIN])
    assert refused.exit_code == 1 and "held-out test set" in refused.output
    assert runner.invoke(cli.app, ["show", TEST_DOMAIN, "--include-test-set"]).exit_code == 0


def test_review_commands_refuse_test_domains(tmp_path, monkeypatch):
    use_db(tmp_path, monkeypatch)
    r = runner.invoke(cli.app, ["review", "approve", TEST_DOMAIN, "industry"])
    assert r.exit_code == 1 and "held-out" in r.output


def test_test_set_is_never_synced(conn):
    seed(conn)
    assert [i["id"] for i in build_inputs(conn)] == [DEV_DOMAIN]


def test_max_spend_overrides_for_one_run_only():
    settings, _ = cli._open(max_spend=3.0)
    assert settings.max_spend_usd == 3.0
    default, _ = cli._open()
    assert default.max_spend_usd == 2.0  # settings.yaml untouched
