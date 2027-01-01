"""Score-change alerts: what counts as a change, and when it's marked as sent."""
import json

import httpx
import pytest
from typer.testing import CliRunner

from signal_scorer import alerts, cli, db
from signal_scorer.config import ROOT
from signal_scorer.models import Account

URL = "https://n8n.example.com/webhook/signal-scorer"


def set_score(conn, domain, score, tier, reasons=("+20: B2B",), provisional=False):
    db.save_result(conn, domain, "score", {"score": score, "tier": tier, "reasons": list(reasons),
                                           "disqualified_by": None, "unknown": [], "provisional": provisional})


def webhook(status=200, seen=None):
    def handle(request):
        if seen is not None:
            seen.append(request)
        return httpx.Response(status)
    return httpx.MockTransport(handle)


def test_first_score_is_remembered_not_reported(conn):
    set_score(conn, "acme.com", 50, "B")
    seen = []
    assert alerts.send(conn, URL, transport=webhook(seen=seen)) == []
    assert seen == []


def test_change_is_sent_once_with_old_and_new(conn):
    db.upsert_accounts(conn, [Account(domain="acme.com", company_name="Acme")])
    set_score(conn, "acme.com", 50, "B", ["+20: B2B", "+30: old"])
    alerts.remember_new(conn)
    set_score(conn, "acme.com", 80, "A", ["+20: B2B", "+60: hiring"])
    seen = []
    alerts.send(conn, URL, token="s3cret", transport=webhook(seen=seen))
    body = json.loads(seen[0].content)
    assert seen[0].headers["X-Signal-Scorer-Token"] == "s3cret"
    assert body["event"] == "score_changes"
    assert body["changes"] == [{
        "domain": "acme.com", "company_name": "Acme", "old_score": 50, "new_score": 80,
        "old_tier": "B", "new_tier": "A", "provisional": False,
        "reasons_added": ["+60: hiring"], "reasons_removed": ["+30: old"]}]
    assert alerts.send(conn, URL, transport=webhook(seen=seen)) == []
    assert len(seen) == 1


def test_same_score_with_reworded_reason_is_not_a_change(conn):
    set_score(conn, "acme.com", 50, "B", ["+12: 13 open roles"])
    alerts.remember_new(conn)
    set_score(conn, "acme.com", 50, "B", ["+12: 14 open roles"])
    assert alerts.find_changes(conn) == []


def test_tier_change_alone_counts(conn):
    set_score(conn, "acme.com", 50, "B")
    alerts.remember_new(conn)
    set_score(conn, "acme.com", 50, "C")
    assert [c["new_tier"] for c in alerts.find_changes(conn)] == ["C"]


def test_failed_webhook_keeps_the_change_for_next_time(conn):
    set_score(conn, "acme.com", 50, "B")
    alerts.remember_new(conn)
    set_score(conn, "acme.com", 80, "A")
    with pytest.raises(alerts.AlertError, match="500"):
        alerts.send(conn, URL, transport=webhook(500))

    def down(request):
        raise httpx.ConnectError("refused")
    with pytest.raises(alerts.AlertError, match="could not reach"):
        alerts.send(conn, URL, transport=httpx.MockTransport(down))
    assert len(alerts.send(conn, URL, transport=webhook())) == 1


def test_held_out_accounts_are_never_sent(conn, monkeypatch):
    monkeypatch.setattr(alerts, "visible", lambda d: d != "held-out.com")
    for domain in ("held-out.com", "acme.com"):
        set_score(conn, domain, 50, "B")
    alerts.remember_new(conn)
    for domain in ("held-out.com", "acme.com"):
        set_score(conn, domain, 80, "A")
    assert [c["domain"] for c in alerts.find_changes(conn)] == ["acme.com"]
    assert [r["domain"] for r in conn.execute("SELECT domain FROM alerted_scores")] == ["acme.com"]


def test_notify_command(tmp_path, monkeypatch):
    path = tmp_path / "scores.db"
    monkeypatch.setenv("SIGNAL_SCORER_DB", str(path))
    urls = {"ALERT_WEBHOOK_URL": None}
    monkeypatch.setattr(cli, "secret", urls.get)
    conn = db.connect(path)
    set_score(conn, "acme.com", 50, "B")
    alerts.remember_new(conn)
    set_score(conn, "acme.com", 80, "A")

    dry = CliRunner().invoke(cli.app, ["notify", "--dry-run"])
    assert dry.exit_code == 0 and "B 50 -> A 80" in dry.output
    assert CliRunner().invoke(cli.app, ["notify"]).exit_code == 1  # nowhere to send

    urls["ALERT_WEBHOOK_URL"] = URL
    real = alerts.send
    monkeypatch.setattr(alerts, "send", lambda c, u, t: real(c, u, t, transport=webhook(503)))
    failed = CliRunner().invoke(cli.app, ["notify"])
    assert failed.exit_code == 1 and "not sent" in failed.output
    monkeypatch.setattr(alerts, "send", lambda c, u, t: real(c, u, t, transport=webhook()))
    sent = CliRunner().invoke(cli.app, ["notify"])
    assert sent.exit_code == 0 and "1 change(s)" in sent.output
    assert alerts.find_changes(conn) == []


def test_workflow_file_is_safe_to_import():
    """It's a template: switched off, no credentials or real addresses, and it answers only
    after its last step, which is what makes a failed email get retried."""
    wf = json.loads((ROOT / "n8n" / "score_change_alert.json").read_text(encoding="utf-8"))
    nodes = {n["type"].split(".")[-1]: n for n in wf["nodes"]}
    assert wf["active"] is False
    assert not any("credentials" in n for n in wf["nodes"])
    assert nodes["webhook"]["parameters"]["responseMode"] == "lastNode"
    assert nodes["webhook"]["parameters"]["authentication"] == "headerAuth"
    assert all(a["value"].endswith("@example.com") for a in nodes["set"]["parameters"]["assignments"]["assignments"])
