"""Held-out accounts: the labeled test set and the random ATS slice.

  data/labels/ground_truth.csv  84 accounts, all fields (rubric in docs/labeling_rubric.md)
  data/labels/ats_slice.csv     30 randomly drawn B2B accounts, ATS only (docs/ats_slice.md)

Nothing is tuned on these accounts, and their pipeline output stays hidden from every
display command and is never synced to HubSpot, so the person labeling them labels blind.
Only `evaluate` looks at them, and only to compare against the labels.
"""
import csv
from functools import lru_cache

from .config import ROOT
from .ingest import normalize_domain

LABELS = ROOT / "data" / "labels" / "ground_truth.csv"
ATS_SLICE = ROOT / "data" / "labels" / "ats_slice.csv"


def _domains(path) -> frozenset[str]:
    if not path.exists():
        return frozenset()
    with path.open(newline="", encoding="utf-8-sig") as f:
        return frozenset(d for d in (normalize_domain(r["domain"]) for r in csv.DictReader(f)) if d)


@lru_cache(maxsize=1)
def test_set_domains() -> frozenset[str]:
    """Every held-out domain: the test set plus the ATS slice."""
    return _domains(LABELS) | _domains(ATS_SLICE)


def visible(domain: str, include_test_set: bool = False) -> bool:
    return include_test_set or domain not in test_set_domains()
