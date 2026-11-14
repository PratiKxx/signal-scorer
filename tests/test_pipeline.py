"""Run-log behaviour: failures are recorded, never fatal; retry-failed reruns only what broke;
the spend cap stops the run cleanly."""
import asyncio

import httpx
import pytest

from signal_scorer import db
from signal_scorer.budget import Budget
from signal_scorer.errors import BudgetExceeded
from signal_scorer.models import Account
from signal_scorer.pipeline import STAGES, Stage, run_pipeline

ACCOUNTS = [Account(domain="good.com"), Account(domain="bad.com"), Account(domain="ugly.com")]


def no_network():
    return httpx.MockTransport(lambda r: httpx.Response(404))


def log_rows(conn, run_id):
    rows = conn.execute("SELECT domain, stage, status, error FROM run_log WHERE run_id = ?", (run_id,))
    return {(r["domain"], r["stage"]): (r["status"], r["error"]) for r in rows}


def test_failed_stage_is_logged_and_does_not_stop_others(conn, settings):
    async def flaky(account, ctx):
        if account.domain == "bad.com":
            raise ValueError("boom")
        return {"ok": True}

    stages = [Stage("first", flaky), Stage("second", lambda a, c: asyncio.sleep(0, {"n": 1}), depends_on=("first",))]
    run_id = asyncio.run(run_pipeline(conn, settings, ACCOUNTS, stages=stages, transport=no_network()))
    log = log_rows(conn, run_id)
    assert log[("good.com", "first")] == ("ok", None)
    assert log[("bad.com", "first")] == ("failed", "ValueError: boom")
    assert log[("bad.com", "second")] == ("skipped", "needs first, which is not ok")
    assert log[("ugly.com", "second")] == ("ok", None)
    assert conn.execute("SELECT status FROM runs WHERE run_id = ?", (run_id,)).fetchone()[0] == "completed"


def test_retry_failed_reruns_only_what_was_not_ok(conn, settings):
    attempts = {}

    async def fails_first_time(account, ctx):
        attempts[account.domain] = attempts.get(account.domain, 0) + 1
        if account.domain == "bad.com" and attempts[account.domain] == 1:
            raise TimeoutError("slow")
        return {}

    stages = [Stage("only", fails_first_time)]
    asyncio.run(run_pipeline(conn, settings, ACCOUNTS, stages=stages, transport=no_network()))
    todo = db.stages_to_retry(conn)
    assert todo == {"bad.com": {"only"}}

    asyncio.run(run_pipeline(conn, settings, ACCOUNTS, stages=stages, only=todo, transport=no_network()))
    assert attempts == {"good.com": 1, "bad.com": 2, "ugly.com": 1}
    assert db.stages_to_retry(conn) == {}


def test_budget_cap_stops_run_cleanly(conn, settings):
    settings.max_spend_usd = 1.0
    accounts = [Account(domain=f"a{i}.com") for i in range(5)]

    async def paid_call(account, ctx):
        ctx.budget.reserve(0.4)            # worst-case cost
        ctx.budget.settle(0.4, 0.35)       # what it actually cost
        return {}

    run_id = asyncio.run(run_pipeline(conn, settings, accounts, stages=[Stage("llm", paid_call)],
                                      transport=no_network()))
    statuses = [s for s, _ in log_rows(conn, run_id).values()]
    assert statuses.count("ok") == 2       # 0.35 + 0.35 spent; a third 0.4 reservation would pass $1.00
    assert statuses.count("skipped") == 3
    run = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    assert run["status"] == "stopped_budget"
    assert "max_spend_usd $1.00 reached" in run["stop_reason"]
    assert run["spent_usd"] == pytest.approx(0.70)
    assert set(db.stages_to_retry(conn)) == {f"a{i}.com" for i in range(2, 5)}  # resumable


def test_budget_reservations_block_concurrent_overshoot():
    b = Budget(1.0)
    b.reserve(0.6)
    with pytest.raises(BudgetExceeded):
        b.reserve(0.6)  # nothing spent yet, but the two reservations together exceed the cap
    assert b.stopped


def test_homepage_stage_records_title_and_falls_back_to_www(conn, settings):
    def handler(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if request.url.host == "nowww.com":
            raise httpx.ConnectError("connection refused")  # bare domain doesn't answer
        return httpx.Response(200, text="<html><title> Acme &amp; Co </title></html>",
                              headers={"content-type": "text/html"})

    run_id = asyncio.run(run_pipeline(conn, settings, [Account(domain="nowww.com")], stages=STAGES[:1],
                                      transport=httpx.MockTransport(handler)))
    assert log_rows(conn, run_id)[("nowww.com", "homepage")] == ("ok", None)
    result = db.get_result(conn, "nowww.com", "homepage")
    assert result["requested_url"] == "https://www.nowww.com/"
    assert result["title"] == "Acme & Co"


def test_homepage_stage_fails_with_reason_when_both_urls_fail(conn, settings):
    transport = httpx.MockTransport(lambda r: httpx.Response(404 if r.url.path == "/robots.txt" else 403,
                                                             headers={"content-type": "text/html"}))
    run_id = asyncio.run(run_pipeline(conn, settings, [Account(domain="blocked.com")], stages=STAGES[:1],
                                      transport=transport))
    status, error = log_rows(conn, run_id)[("blocked.com", "homepage")]
    assert status == "failed"
    assert "https://blocked.com/: HTTP 403" in error and "https://www.blocked.com/: HTTP 403" in error
