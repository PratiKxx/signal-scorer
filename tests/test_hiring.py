"""ATS detection and hiring signals, against real responses recorded from dev-set companies
(see scripts/record_fixtures.py). No live network."""
import asyncio
import gzip
import json
from pathlib import Path

import httpx
import pytest

from signal_scorer import db
from signal_scorer.hiring import (Job, board_token_candidates, bucket_for, count_tool_mentions,
                                  find_board_link, parse_jobs)
from signal_scorer.models import Account
from signal_scorer.pipeline import STAGES, run_pipeline

FIX = Path(__file__).parent / "fixtures"


def fixture_json(name):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


def fixture_html(name):
    return gzip.decompress((FIX / name).read_bytes()).decode("utf-8")


# --- pure functions -------------------------------------------------------------------

@pytest.mark.parametrize("domain, name, expected", [
    ("gong.io", "Gong", "gongio"),                       # real: Gong's Greenhouse token
    ("cockroachlabs.com", "Cockroach Labs", "cockroach-labs"),
    ("cockroachlabs.com", "Cockroach Labs", "cockroach"),
    ("getdbt.com", "dbt Labs", "dbt"),                   # get- prefix stripped
    ("konghq.com", None, "kong"),                        # -hq suffix stripped
])
def test_token_candidates_include(domain, name, expected):
    assert expected in board_token_candidates(domain, name)


def test_token_candidates_start_with_domain_label_and_have_no_duplicates():
    cands = board_token_candidates("asana.com", "Asana")
    assert cands[0] == "asana" and len(cands) == len(set(cands))


@pytest.mark.parametrize("text, expected", [
    ('<script src="https://boards.greenhouse.io/embed/job_board/js?for=acme">', ("greenhouse", "acme")),
    ('<a href="https://job-boards.greenhouse.io/sourcegraph91/jobs/123">', ("greenhouse", "sourcegraph91")),
    ("https://boards.greenhouse.io/embed/job_board?for=acme-inc", ("greenhouse", "acme-inc")),
    ('href="https://jobs.lever.co/outreach/c9d6"', ("lever", "outreach")),
    ('href="https://jobs.ashbyhq.com/Linear%20App"', ("ashby", "Linear App")),
    ('href="https://acme.wd5.myworkdayjobs.com/External"', ("other", "workday")),
    ('<a href="/careers">Careers</a>', None),
])
def test_find_board_link(text, expected):
    assert find_board_link(text) == expected


@pytest.mark.parametrize("title, bucket", [
    ("Sales Engineer", "sales"),                         # pre-sales: sales wins over engineering
    ("Senior Manager, Revenue Operations", "revops"),
    ("Sales Operations Analyst", "revops"),              # revops is checked before sales
    ("Sales Development Representative", "sales"),
    ("Enterprise Account Executive", "sales"),
    ("Product Marketing Manager", "marketing"),
    ("Senior Software Engineer, Platform", "engineering"),
    ("Technical Recruiter", "other"),
])
def test_bucket_for(title, bucket):
    assert bucket_for(title) == bucket


def test_greenhouse_content_is_unescaped_to_plain_text():
    jobs, names = parse_jobs("greenhouse", fixture_json("greenhouse_grafanalabs.json"))
    assert names == {"Grafana Labs"}
    assert all("&lt;" not in j.text and "<p>" not in j.text for j in jobs)


def test_template_text_does_not_count_but_real_requirements_do():
    """Real Grafana postings: all 8 carry a customer list naming Salesforce; 4 AE roles
    also say 'manage your sales pipeline in Salesforce'. Only the 4 should count."""
    jobs, _ = parse_jobs("greenhouse", fixture_json("greenhouse_grafanalabs.json"))
    assert sum("salesforce" in j.text.lower() for j in jobs) == 8
    assert count_tool_mentions(jobs, own_label="grafana")["Salesforce"] == 4


def test_own_product_is_not_counted_as_a_tool():
    jobs = [Job("Account Executive", "You will sell Gong. Experience with Salesforce required.")]
    counts = count_tool_mentions(jobs, own_label="gong")
    assert counts == {"Salesforce": 1}


def test_small_boards_are_not_filtered():
    """With fewer than 3 role families there's no way to tell template from requirement."""
    jobs = [Job("Account Executive", "We use HubSpot daily.")] * 3
    assert count_tool_mentions(jobs, own_label="acme")["HubSpot"] == 3


# --- the whole stage against a fake network serving the recorded responses -------------

def serve(routes: dict[str, tuple[int, str, str]]):
    """MockTransport: exact URL -> (status, body, content-type); everything else 404."""
    def handler(request):
        status, body, ctype = routes.get(str(request.url), (404, "not found", "text/plain"))
        return httpx.Response(status, text=body, headers={"content-type": ctype})
    return httpx.MockTransport(handler)


def run_hiring(conn, settings, account, routes):
    stages = [s for s in STAGES if s.name in ("homepage", "hiring")]
    asyncio.run(run_pipeline(conn, settings, [account], stages=stages, transport=serve(routes)))
    return db.get_result(conn, account.domain, "hiring")


JSON, HTML = "application/json", "text/html; charset=utf-8"


def test_guessed_token_confirmed_by_board_company_name(conn, settings):
    routes = {"https://boards-api.greenhouse.io/v1/boards/grafanalabs/jobs?content=true":
              (200, (FIX / "greenhouse_grafanalabs.json").read_text(encoding="utf-8"), JSON)}
    h = run_hiring(conn, settings, Account(domain="grafana.com", company_name="Grafana Labs"), routes)
    assert (h["ats"], h["board_token"], h["method"]) == ("greenhouse", "grafanalabs", "guess_confirmed")
    assert h["confidence"] == 0.85 and "Grafana Labs" in h["evidence"]
    assert h["total_roles"] == 8 and h["roles_by_bucket"]["sales"] == 4


def test_lever_guess_confirmed_by_posting_text(conn, settings):
    routes = {"https://api.lever.co/v0/postings/outreach?mode=json":
              (200, (FIX / "lever_outreach.json").read_text(encoding="utf-8"), JSON)}
    h = run_hiring(conn, settings, Account(domain="outreach.io", company_name="Outreach"), routes)
    assert (h["ats"], h["method"], h["total_roles"]) == ("lever", "guess_confirmed", 6)
    assert "mentions 'outreach'" in h["evidence"]


def test_ashby_guess(conn, settings):
    routes = {"https://api.ashbyhq.com/posting-api/job-board/webflow":
              (200, (FIX / "ashby_webflow.json").read_text(encoding="utf-8"), JSON)}
    h = run_hiring(conn, settings, Account(domain="webflow.com", company_name="Webflow"), routes)
    assert (h["ats"], h["board_token"], h["total_roles"]) == ("ashby", "webflow", 6)


def test_unguessable_token_found_via_careers_page(conn, settings):
    """Real case: Sourcegraph's Greenhouse token is 'sourcegraph91'; no guess finds it,
    but sourcegraph.com/jobs links to the board."""
    routes = {
        "https://sourcegraph.com/": (200, fixture_html("sourcegraph_home.html.gz"), HTML),
        "https://sourcegraph.com/jobs": (200, fixture_html("sourcegraph_jobs.html.gz"), HTML),
        "https://boards-api.greenhouse.io/v1/boards/sourcegraph91/jobs?content=true":
            (200, (FIX / "greenhouse_sourcegraph91.json").read_text(encoding="utf-8"), JSON),
    }
    h = run_hiring(conn, settings, Account(domain="sourcegraph.com", company_name="Sourcegraph"), routes)
    assert (h["ats"], h["board_token"], h["method"], h["confidence"]) == \
        ("greenhouse", "sourcegraph91", "careers_page", 0.95)


def test_board_that_never_names_the_company_is_low_confidence(conn, settings):
    other_company = {"jobs": [{"title": "Account Executive", "content": "Join Initech!", "company_name": "Initech"}]}
    routes = {"https://boards-api.greenhouse.io/v1/boards/front/jobs?content=true": (200, json.dumps(other_company), JSON)}
    h = run_hiring(conn, settings, Account(domain="front.com", company_name="Front"), routes)
    assert (h["method"], h["confidence"]) == ("guess_unconfirmed", 0.5)


def test_empty_guessed_board_is_not_found_not_zero_roles(conn, settings):
    """Real case: pipedrive and highspot have empty Lever boards they no longer use."""
    routes = {"https://api.lever.co/v0/postings/pipedrive?mode=json": (200, "[]", JSON)}
    h = run_hiring(conn, settings, Account(domain="pipedrive.com", company_name="Pipedrive"), routes)
    assert h["ats"] is None and h["total_roles"] is None
    assert "empty lever board 'pipedrive'" in h["evidence"]


def test_other_ats_named_from_careers_page(conn, settings):
    routes = {"https://acme.com/": (200, '<a href="https://acme.wd1.myworkdayjobs.com/Careers">Jobs</a>', HTML)}
    h = run_hiring(conn, settings, Account(domain="acme.com"), routes)
    assert (h["ats"], h["ats_vendor"], h["total_roles"]) == ("other", "workday", None)


def test_changed_api_shape_fails_loudly(conn, settings):
    routes = {"https://boards-api.greenhouse.io/v1/boards/acme/jobs?content=true": (200, '{"postings": []}', JSON)}
    run_id = asyncio.run(run_pipeline(conn, settings, [Account(domain="acme.com")],
                                      stages=[s for s in STAGES if s.name == "hiring"], transport=serve(routes)))
    status, error = conn.execute("SELECT status, error FROM run_log WHERE run_id = ?", (run_id,)).fetchone()
    assert status == "failed" and "unexpected greenhouse response shape" in error


# --- several boards share the company's name (found on nooks.ai and tryprofound.com) -----

def gh(token, name, *titles):
    jobs = [{"title": t, "content": "", "company_name": name} for t in titles]
    return {f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true": (200, json.dumps({"jobs": jobs}), JSON)}


def ashby(token, name, *titles):
    jobs = [{"title": t, "descriptionPlain": f"{name} is growing."} for t in titles]
    return {f"https://api.ashbyhq.com/posting-api/job-board/{token}": (200, json.dumps({"jobs": jobs}), JSON)}


NOOKS = Account(domain="nooks.ai", company_name="Nooks")
PROFOUND = Account(domain="tryprofound.com", company_name="Profound")
PROFOUND_BOARDS = {**gh("profound", "ProFound", "Scientist I, Materials Management"),
                   **ashby("profound", "Profound", "Account Executive", "GTM Engineer, Pre-Sales")}


def test_board_with_only_an_evergreen_post_does_not_hide_the_live_board(conn, settings):
    routes = {**gh("nooks", "Nooks", "General Interest Application"),
              **ashby("nooks", "Nooks", "Account Executive", "GTM Engineer")}
    h = run_hiring(conn, settings, NOOKS, routes)
    assert (h["ats"], h["method"], h["total_roles"]) == ("ashby", "guess_confirmed", 2)


def test_only_an_evergreen_board_is_unknown_not_zero_roles(conn, settings):
    h = run_hiring(conn, settings, NOOKS, gh("nooks", "Nooks", "General Interest Application"))
    assert h["ats"] is None and h["total_roles"] is None


def test_same_name_on_two_boards_is_settled_by_the_careers_page(conn, settings):
    routes = {**PROFOUND_BOARDS, "https://tryprofound.com/careers":
              (200, '<a href="https://jobs.ashbyhq.com/profound">Open roles</a>', HTML)}
    h = run_hiring(conn, settings, PROFOUND, routes)
    assert (h["ats"], h["method"], h["confidence"]) == ("ashby", "careers_page", 0.95)


def test_same_name_on_two_boards_without_a_link_is_low_confidence(conn, settings):
    h = run_hiring(conn, settings, PROFOUND, PROFOUND_BOARDS)
    assert (h["ats"], h["method"], h["confidence"]) == ("ashby", "guess_ambiguous", 0.6)
    assert "greenhouse 'profound'" in h["evidence"]


def test_broken_second_ats_does_not_lose_a_confirmed_board(conn, settings):
    routes = {**gh("acme", "Acme", "Account Executive"),
              "https://api.lever.co/v0/postings/acme?mode=json": (403, "no", "text/plain")}
    h = run_hiring(conn, settings, Account(domain="acme.com", company_name="Acme"), routes)
    assert (h["ats"], h["method"]) == ("greenhouse", "guess_confirmed")
