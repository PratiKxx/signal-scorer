"""The held-out test set: the domains in data/labels/ground_truth.csv.

Nothing is tuned on these accounts, and their pipeline output stays hidden from every
display command and is never synced to HubSpot, so the person labeling them can label
blind. Only `evaluate` looks at them, and only to compare against the labels.
"""
import csv
from functools import lru_cache

from .config import ROOT
from .ingest import normalize_domain

LABELS = ROOT / "data" / "labels" / "ground_truth.csv"


@lru_cache(maxsize=1)
def test_set_domains() -> frozenset[str]:
    if not LABELS.exists():
        return frozenset()
    with LABELS.open(newline="", encoding="utf-8-sig") as f:
        return frozenset(d for d in (normalize_domain(r["domain"]) for r in csv.DictReader(f)) if d)


def visible(domain: str, include_test_set: bool = False) -> bool:
    return include_test_set or domain not in test_set_domains()
