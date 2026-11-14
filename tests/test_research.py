"""LLM research + enrichment, with the Anthropic client replaced by a fake. No network,
no spend. The homepage is Netlify's real recorded page."""
import asyncio
import gzip
import json
from pathlib import Path
from types import SimpleNamespace

import httpx

from signal_scorer import db
from signal_scorer.models import Industry
from signal_scorer.pipeline import STAGES, run_pipeline, with_downstream
from signal_scorer.research import (ANSWER_SCHEMA, SYSTEM, FieldAnswer, ResearchAnswer, quote_in,
                                    validate)

FIX = Path(__file__).parent / "fixtures"
NETLIFY_HTML = gzip.decompress((FIX / "home_netlify.html.gz").read_bytes()).decode("utf-8")
ACCOUNT = SimpleNamespace(domain="netlify.com", company_name="Netlify")


# --- evidence check -------------------------------------------------------------------

def test_quote_check_ignores_case_whitespace_and_curly_quotes():
    source = "Netlify’s platform:\n  Deploy   INSTANTLY on production infrastructure."
    assert quote_in("netlify's platform: deploy instantly", source)
    assert quote_in('"Deploy instantly on production infrastructure."', source)


def test_quote_check_accepts_trimmed_quotes_but_every_piece_must_exist():
    source = "Create with AI or code, deploy instantly on production infrastructure."
    assert quote_in("Create with AI ... production infrastructure", source)
    assert not quote_in("Create with AI ... trusted by 5,000 employees", source)


def test_quote_check_rejects_invented_and_empty_quotes():
    assert not quote_in("We have 1,200 employees", "Deploy instantly.")
    assert not quote_in("...", "anything")


def answer(**overrides) -> ResearchAnswer:
    base = {f: FieldAnswer(value=None, confidence=0, evidence=None)
            for f in ("industry", "employee_band", "business_model", "description")}
    base.update({k: FieldAnswer(**v) for k, v in overrides.items()})
    return ResearchAnswer(**base)


def test_validate_outcomes():
    source = "The platform for developers. Deploy instantly."
    result = validate(answer(
        industry={"value": "developer_tools", "confidence": 0.9, "evidence": "The platform for developers"},
        employee_band={"value": "201-1000", "confidence": 0.8, "evidence": "a team of 500 people"},
        business_model={"value": "B2B", "confidence": 0.7, "evidence": ""},
        description={"value": "Deploy platform for developers.", "confidence": 1.4, "evidence": "Deploy instantly."},
    ), source)
    assert result["industry"]["outcome"] == "ok" and result["industry"]["value"] == "developer_tools"
    assert result["employee_band"] == {"value": None, "confidence": 0.0, "evidence": "a team of 500 people",
                                       "outcome": "evidence_not_found", "model_value": "201-1000"}
    assert result["business_model"]["outcome"] == "missing_evidence"
    assert result["description"]["confidence"] == 1.0  # clamped to 0..1


def test_value_outside_fixed_list_is_nulled():
    result = validate(answer(industry={"value": "devtools", "confidence": 0.9, "evidence": "developers"}),
                      "for developers")
    assert result["industry"]["outcome"] == "invalid_value"


def test_schema_and_prompt_use_exactly_the_rubric_enums():
    enum = ANSWER_SCHEMA["properties"]["industry"]["properties"]["value"]["anyOf"][0]["enum"]
    assert enum == [e.value for e in Industry]
    for value in enum:
        assert value in SYSTEM, f"prompt doesn't describe {value}"
    assert set(ANSWER_SCHEMA["required"]) == {"industry", "employee_band", "business_model", "description"}


# --- the stage, with a fake client ----------------------------------------------------

class FakeClient:
    """Stands in for anthropic.AsyncAnthropic; records every request it receives."""

    def __init__(self, payload=None, stop_reason="end_turn", model="claude-opus-5-5", latency=0.0):
        self.calls = []
        self.payload, self.stop_reason, self.model, self.latency = payload, stop_reason, model, latency
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs):
        self.calls.append(kwargs)
        await asyncio.sleep(self.latency)  # real calls take seconds, so other accounts queue up
        return SimpleNamespace(
            model=self.model, stop_reason=self.stop_reason,
            stop_details=SimpleNamespace(category="cyber") if self.stop_reason == "refusal" else None,
            content=[SimpleNamespace(type="thinking", thinking=""),
                     SimpleNamespace(type="text", text=json.dumps(self.payload))],
            usage=SimpleNamespace(input_tokens=3000, output_tokens=500))


GOOD_PAYLOAD = {
    "industry": {"value": "developer_tools", "confidence": 0.85,
                 "evidence": "From AI tools or Git to global deployment in seconds."},
    "employee_band": {"value": "201-1000", "confidence": 0.6, "evidence": "Netlify has 400 employees"},  # invented
    "business_model": {"value": "B2B", "confidence": 0.8, "evidence": "Enterprise"},
    "description": {"value": "Platform to build and deploy web apps.", "confidence": 0.9,
                    "evidence": "One platform to build and ship."},
}


def netlify_site():
    def handler(request):
        if str(request.url) == "https://netlify.com/":
            return httpx.Response(200, text=NETLIFY_HTML, headers={"content-type": "text/html"})
        return httpx.Response(404)
    return httpx.MockTransport(handler)


def run(conn, settings, llm, stage_names=("homepage", "research", "enrich"), accounts=None):
    stages = [s for s in STAGES if s.name in stage_names]
    accounts = accounts or [SimpleNamespace(domain="netlify.com", company_name="Netlify")]
    return asyncio.run(run_pipeline(conn, settings, accounts, stages=stages,
                                    transport=netlify_site(), llm=llm))


def log(conn, run_id):
    return {(r["domain"], r["stage"]): (r["status"], r["error"])
            for r in conn.execute("SELECT * FROM run_log WHERE run_id = ?", (run_id,))}


def test_research_keeps_quoted_fields_and_nulls_invented_ones(conn, settings):
    client = FakeClient(GOOD_PAYLOAD)
    run(conn, settings, client)
    r = db.get_result(conn, "netlify.com", "research")
    assert r["fields"]["industry"]["outcome"] == "ok"
    assert r["fields"]["employee_band"]["outcome"] == "evidence_not_found"
    assert r["fields"]["employee_band"]["value"] is None
    assert r["cost_usd"] == (3000 * 4 + 500 * 20) / 1_000_000  # opus 5.5 prices from settings.yaml


def test_request_shape(conn, settings):
    client = FakeClient(GOOD_PAYLOAD)
    run(conn, settings, client)
    call = client.calls[0]
    assert call["model"] == settings.llm.model
    assert call["output_config"]["format"]["schema"] == ANSWER_SCHEMA
    assert call["fallbacks"] == "default" and call["betas"] == ["server-side-fallback-2026-07-01"]
    assert "One platform to build and ship." in call["messages"][0]["content"]  # meta description sent


def test_enrich_prefers_meta_description_and_records_why_llm_lost(conn, settings):
    run(conn, settings, FakeClient(GOOD_PAYLOAD))
    rec = db.get_result(conn, "netlify.com", "enrich")
    assert rec["fields"]["description"]["source"] == "homepage_meta"
    assert rec["fields"]["industry"] == {
        "value": "developer_tools", "confidence": 0.85, "source": "llm",
        "evidence": "From AI tools or Git to global deployment in seconds.",
        "tried": ["human: no correction", "llm: ok"]}
    assert rec["fields"]["employee_band"]["value"] is None
    assert rec["fields"]["employee_band"]["tried"] == ["human: no correction", "llm: evidence_not_found"]


def test_human_correction_beats_model(conn, settings):
    conn.execute("INSERT INTO overrides VALUES ('netlify.com', 'industry', 'data_ai', 'checked site', '')")
    run(conn, settings, FakeClient(GOOD_PAYLOAD))
    f = db.get_result(conn, "netlify.com", "enrich")["fields"]["industry"]
    assert (f["value"], f["source"], f["confidence"]) == ("data_ai", "human", 1.0)


def test_no_api_key_skips_research_but_enrich_still_runs(conn, settings):
    run_id = run(conn, settings, llm=None)
    assert log(conn, run_id)[("netlify.com", "research")] == ("skipped", "no ANTHROPIC_API_KEY in .env")
    assert log(conn, run_id)[("netlify.com", "enrich")][0] == "ok"
    assert db.get_result(conn, "netlify.com", "enrich")["fields"]["industry"]["tried"] == \
        ["human: no correction", "llm: research stage has no result"]


def test_refusal_is_a_logged_failure(conn, settings):
    run_id = run(conn, settings, FakeClient(GOOD_PAYLOAD, stop_reason="refusal"))
    assert log(conn, run_id)[("netlify.com", "research")] == ("failed", "StageError: model refused (category: cyber)")


def test_spend_cap_stops_before_the_call_is_made(conn, settings):
    settings.max_spend_usd = 0.01  # less than one worst-case reservation
    client = FakeClient(GOOD_PAYLOAD)
    run_id = run(conn, settings, client)
    status, error = log(conn, run_id)[("netlify.com", "research")]
    assert status == "skipped" and "max_spend_usd $0.01 reached" in error
    assert client.calls == []
    assert conn.execute("SELECT status FROM runs WHERE run_id = ?", (run_id,)).fetchone()[0] == "stopped_budget"


def test_queued_calls_do_not_hold_reservations(conn, settings):
    """Regression (live run, 2026-11-13): every queued account reserved its worst case
    before waiting for an API slot, so 27 queued accounts 'used up' $2 while 20 real calls
    cost $0.58. Only the calls actually running may hold a reservation."""
    accounts = [SimpleNamespace(domain=f"site{i}.com", company_name=None) for i in range(12)]
    any_site = httpx.MockTransport(lambda r: httpx.Response(
        200 if r.url.path == "/" else 404, text=NETLIFY_HTML, headers={"content-type": "text/html"}))
    one_reservation = 0.09  # ~ (system + page) / 3 tokens in, plus 4000 tokens out, at opus 5.5 prices
    settings.max_spend_usd = 12 * 0.022 + 4 * one_reservation  # all real costs + 4 in flight fit
    client = FakeClient(GOOD_PAYLOAD, latency=0.05)
    run_id = asyncio.run(run_pipeline(conn, settings, accounts, transport=any_site, llm=client,
                                      stages=[s for s in STAGES if s.name in ("homepage", "research")]))
    statuses = [r[0] for r in conn.execute(
        "SELECT status FROM run_log WHERE run_id = ? AND stage = 'research'", (run_id,))]
    assert statuses == ["ok"] * 12
    assert len(client.calls) == 12


def test_unknown_fallback_model_is_priced_at_the_most_expensive_rate(conn, settings):
    run(conn, settings, FakeClient(GOOD_PAYLOAD, model="claude-something-new"))
    top = max(settings.llm.prices.values(), key=lambda p: p.output)
    assert db.get_result(conn, "netlify.com", "research")["cost_usd"] == \
        (3000 * top.input + 500 * top.output) / 1_000_000


def test_rerun_with_same_evidence_reuses_the_answer_without_paying(conn, settings):
    client = FakeClient(GOOD_PAYLOAD)
    run(conn, settings, client)
    run(conn, settings, client)
    assert len(client.calls) == 1


def test_changed_evidence_or_model_asks_again(conn, settings):
    client = FakeClient(GOOD_PAYLOAD)
    run(conn, settings, client)
    settings.llm.model = "claude-sonnet-5-5"
    run(conn, settings, client)
    assert len(client.calls) == 2


def test_retrying_a_stage_reruns_everything_after_it():
    assert with_downstream({"a.com": {"research"}}) == {"a.com": {"research", "enrich", "score"}}
    assert with_downstream({"a.com": {"homepage"}})["a.com"] == {s.name for s in STAGES}


def test_retry_never_adds_stages_an_account_never_ran():
    """An account run with --stages homepage,hiring must not pick up paid research on retry."""
    ran = {"a.com": {"homepage", "hiring"}}
    assert with_downstream({"a.com": {"homepage"}}, ran=ran) == {"a.com": {"homepage", "hiring"}}
