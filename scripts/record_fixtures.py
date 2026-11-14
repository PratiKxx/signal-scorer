"""Write test fixtures from real responses in the local cache (dev-set companies only).

Tests must never hit the network, but fake data hides real-world mess (escaped HTML,
boilerplate footers, odd tokens like "sourcegraph91"). So fixtures are real responses,
trimmed to a few jobs to keep the repo small. Run `signal-scorer run` first, then:
    uv run python scripts/record_fixtures.py
"""
import gzip
import json
import re
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "tests" / "fixtures"
conn = sqlite3.connect(ROOT / "data" / "signal_scorer.db")


def body(url: str) -> str:
    row = conn.execute("SELECT body FROM http_cache WHERE url = ?", (url,)).fetchone()
    if not row:
        raise SystemExit(f"not in cache: {url} (run `signal-scorer run` first)")
    return row[0]


def save_json(name: str, data) -> None:
    (OUT / name).write_text(json.dumps(data, indent=1), encoding="utf-8")


def save_html_gz(name: str, text: str) -> None:
    (OUT / name).write_bytes(gzip.compress(text.encode("utf-8")))


# Grafana: every posting carries a customer list naming Salesforce (template text);
# some also require Salesforce for real. Keep 4 of each kind.
gh = json.loads(body("https://boards-api.greenhouse.io/v1/boards/grafanalabs/jobs?content=true"))
real = [j for j in gh["jobs"] if re.search(r"pipeline in salesforce", j["content"], re.I)][:4]
other = [j for j in gh["jobs"] if j not in real and not re.search(r"salesforce", re.sub(
    r"Customers, including[^.]*", "", j["content"]), re.I)][:4]
save_json("greenhouse_grafanalabs.json", {"jobs": real + other, "meta": {"total": 8}})

lever = json.loads(body("https://api.lever.co/v0/postings/outreach?mode=json"))
save_json("lever_outreach.json", lever[:6])

ashby = json.loads(body("https://api.ashbyhq.com/posting-api/job-board/webflow"))
save_json("ashby_webflow.json", {**ashby, "jobs": ashby["jobs"][:6]})

sg = json.loads(body("https://boards-api.greenhouse.io/v1/boards/sourcegraph91/jobs?content=true"))
save_json("greenhouse_sourcegraph91.json", {"jobs": sg["jobs"][:3], "meta": {"total": 3}})
save_html_gz("sourcegraph_home.html.gz", body("https://sourcegraph.com/"))
save_html_gz("sourcegraph_jobs.html.gz", body("https://sourcegraph.com/jobs"))

for domain, url in [("netlify", "https://netlify.com/"), ("circleci", "https://circleci.com/"),
                    ("fivetran", "https://fivetran.com/")]:
    save_html_gz(f"home_{domain}.html.gz", body(url))

print("wrote", sorted(p.name for p in OUT.iterdir()))
