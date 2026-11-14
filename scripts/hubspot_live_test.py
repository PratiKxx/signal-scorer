"""Live check of the HubSpot sync: idempotency, and why we don't search before writing.

Syncs every scored account twice, seconds apart, and polls the search API to time how long
new records take to become searchable. WRITES to the HubSpot portal in .env (creates or
updates one Company per scored account), so point it at a test portal.

Result on 2026-11-13 (30 dev accounts, free portal):
  sync 1: created 30 | search right after: 0/30 visible
  sync 2 (1.5s later): created 0, updated 30, same record IDs
  search saw all 30 only after 9.2-11.4s | list-endpoint duplicate check: none

    uv run python scripts/hubspot_live_test.py
"""
import time
from pathlib import Path

from signal_scorer import db
from signal_scorer.config import ROOT, load_settings, secret
from signal_scorer.hubspot import HubSpot, find_duplicates, sync

hs = HubSpot(secret("HUBSPOT_TOKEN"))
conn = db.connect(load_settings().db_file())
OUT = ROOT / "out"


def search_count() -> int:
    """How many companies the SEARCH API can see with an ss_domain_key right now."""
    r = hs.request("POST", "/crm/v3/objects/companies/search", json={
        "filterGroups": [{"filters": [{"propertyName": "ss_domain_key", "operator": "HAS_PROPERTY"}]}],
        "properties": ["ss_domain_key"], "limit": 100})
    r.raise_for_status()
    return r.json()["total"]


t0 = time.monotonic()
first = sync(conn, hs, dry_run=False, min_tier="DQ", out_dir=OUT)
t_sync1 = time.monotonic() - t0
print(f"SYNC 1 ({t_sync1:.1f}s): schema={first['schema']}")
print(f"        created={first['created']} updated={first['updated']} failed={first['failed']}")

seen_right_after = search_count()
print(f"SEARCH immediately after sync 1: {seen_right_after}/30 visible "
      f"-> search-then-create would have duplicated {30 - seen_right_after}")

second = sync(conn, hs, dry_run=False, min_tier="DQ", out_dir=OUT)
print(f"SYNC 2 ({time.monotonic() - t0:.1f}s after start): created={second['created']} "
      f"updated={second['updated']} failed={second['failed']}")
same_ids = all(second["hubspot_ids"][k] == v for k, v in first["hubspot_ids"].items())
print(f"        same HubSpot record IDs as sync 1: {same_ids}")

timeline = []
while time.monotonic() - t0 < 120:
    n = search_count()
    timeline.append((round(time.monotonic() - t0, 1), n))
    if n >= 30:
        break
    time.sleep(2)
print("SEARCH visibility over time (seconds since sync 1 began, count):", timeline)

d = find_duplicates(hs)
print(f"LIST-endpoint duplicate check: by ss_domain_key={d['by_ss_domain_key'] or 'none'}, "
      f"by domain={d['by_domain'] or 'none'}, companies with a domain={d['companies_with_domain']}")
