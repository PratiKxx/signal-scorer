"""Build the random ATS slice: 30 B2B domains drawn without looking at their job boards.

Why: the 84-account test set came from a list of companies known to use Greenhouse or
Lever, which flatters ATS detection. This slice measures ATS detection on companies chosen
for a different reason, so the README can report both numbers.

Frame: the public Y Combinator company directory (community mirror, yc-oss), filtered to
Active, B2B, has a website, team size >= 11; minus every dev, test and adopt-test domain.
Then a seeded random sample. The frame's own bias (YC companies lean toward Ashby and
Greenhouse) is documented in docs/ats_slice.md.

Writes a BLIND template (domain + label columns only, no pipeline output):
    data/labels/ats_slice.csv
Re-running with the same frame snapshot and seed gives the same 30 domains.

    uv run python scripts/make_ats_slice.py
"""
import csv
import hashlib
import json
import random
import sys
from datetime import date
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from signal_scorer.ingest import normalize_domain  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
FRAME_URL = "https://yc-oss.github.io/api/companies/all.json"
SEED = 20261113
SIZE = 30
MIN_TEAM = 11
OUT = ROOT / "data" / "labels" / "ats_slice.csv"
FRAME_NOTE = ROOT / "data" / "labels" / "ats_slice_frame.json"


def domains_in(path: Path) -> set[str]:
    with path.open(newline="", encoding="utf-8-sig") as f:
        return {normalize_domain(r["domain"]) for r in csv.DictReader(f)}


def main() -> None:
    if OUT.exists() and any(row.get("ats") for row in csv.DictReader(OUT.open(encoding="utf-8-sig"))):
        raise SystemExit(f"{OUT} already has labels; refusing to overwrite them.")
    r = httpx.get(FRAME_URL, timeout=60, follow_redirects=True,
                  headers={"User-Agent": "signal-scorer/0.1 (open-source B2B account research tool)"})
    r.raise_for_status()
    sha = hashlib.sha256(r.content).hexdigest()
    companies = r.json()

    used = (domains_in(ROOT / "data" / "sample_accounts.csv") | domains_in(ROOT / "data" / "labels" / "ground_truth.csv")
            | domains_in(ROOT / "data" / "adopt_test_accounts.csv"))
    frame = {}
    for c in companies:
        domain = normalize_domain(c.get("website"))
        if (c.get("status") == "Active" and c.get("industry") == "B2B" and domain
                and (c.get("team_size") or 0) >= MIN_TEAM and domain not in used):
            frame.setdefault(domain, c["slug"])  # one entry per domain
    population = sorted(frame)                    # sorted, so the draw doesn't depend on file order
    sample = sorted(random.Random(SEED).sample(population, SIZE))

    with OUT.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["domain", "ats", "notes"])
        for d in sample:
            w.writerow([d, "", ""])
    FRAME_NOTE.write_text(json.dumps({
        "frame_url": FRAME_URL, "fetched_on": date.today().isoformat(), "frame_sha256": sha,
        "companies_in_source": len(companies), "frame_size_after_filters": len(population),
        "filters": f"status=Active, industry=B2B, has website, team_size>={MIN_TEAM}, not in dev/test/adopt sets",
        "seed": SEED, "sample_size": SIZE}, indent=2), encoding="utf-8")
    print(f"frame: {len(population)} of {len(companies)} companies; sampled {SIZE} -> {OUT}")


if __name__ == "__main__":
    main()
