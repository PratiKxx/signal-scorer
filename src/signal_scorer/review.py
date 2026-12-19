"""Human review queue: low-confidence fields go to a person, and their answers win.

A correction is stored in the `overrides` table. The enrichment chain checks that table
first, so a correction takes effect on every later run and is never overwritten by the
model. The model's original answer stays in the research results, so the eval still
measures the machine, not the machine plus your fixes.
"""
import csv
from pathlib import Path

from . import db
from .models import BusinessModel, EmployeeBand, Industry

REVIEW_FIELDS = ("industry", "employee_band", "business_model", "description")
ALLOWED = {"industry": Industry, "employee_band": EmployeeBand, "business_model": BusinessModel}
TIER_ORDER = {"A": 0, "B": 1, "C": 2, "DQ": 3, None: 4}
QUEUE_COLUMNS = ["domain", "company_name", "tier", "score", "field", "value", "confidence",
                 "source", "why", "evidence"]


def build_queue(conn, threshold: float) -> list[dict]:
    """Every field below the threshold, highest-value accounts first, so a reviewer with
    ten minutes spends them on A-tier accounts rather than ones we'd never call."""
    rows = []
    for (domain,) in conn.execute("SELECT domain FROM results WHERE stage = 'enrich' ORDER BY domain"):
        record = db.get_result(conn, domain, "enrich")
        scored = db.get_result(conn, domain, "score") or {}
        for name in REVIEW_FIELDS:
            f = record["fields"][name]
            if f["confidence"] >= threshold:
                continue
            why = f"no value ({f['tried'][-1]})" if f["value"] is None else f"confidence {f['confidence']:.2f} < {threshold}"
            rows.append({"domain": domain, "company_name": record["company_name"] or "",
                         "tier": scored.get("tier"), "score": scored.get("score"), "field": name,
                         "value": f["value"] or "", "confidence": f["confidence"],
                         "source": f["source"] or "", "why": why, "evidence": f["evidence"] or ""})
    for item in db.get_review_items(conn):
        if item["kind"] == "ambiguous_crm_match":
            scored = db.get_result(conn, item["domain"], "score") or {}
            ids = item["detail"]["hubspot_ids"]
            rows.append({"domain": item["domain"], "company_name": "", "tier": scored.get("tier"),
                         "score": scored.get("score"), "field": "crm_match", "value": ", ".join(ids),
                         "confidence": 0.0, "source": "hubspot", "why": "ambiguous_crm_match",
                         "evidence": f"{len(ids)} HubSpot companies have this domain and no ss_domain_key. "
                                     "Merge or delete the extras in HubSpot, then rerun sync."})
        elif item["kind"] == "crm_conflict":
            scored = db.get_result(conn, item["domain"], "score") or {}
            for c in item["detail"]["conflicts"]:
                rows.append({"domain": item["domain"], "company_name": "", "tier": scored.get("tier"),
                             "score": scored.get("score"), "field": c["field"], "value": c["ours"] or "",
                             "confidence": 0.0, "source": "hubspot",
                             "why": f"crm_conflict: HubSpot has {' '.join(str(c['crm']).split())[:40]}", "evidence": c["note"]})
    return sorted(rows, key=lambda r: (TIER_ORDER.get(r["tier"], 4), -(r["score"] or 0), r["domain"], r["field"]))


def write_queue(rows: list[dict], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=QUEUE_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)


def check_value(field: str, value: str) -> str:
    """Corrections must use the same fixed values as the rubric, or the eval breaks."""
    if field not in REVIEW_FIELDS:
        raise ValueError(f"unknown field {field!r}; choose from {', '.join(REVIEW_FIELDS)}")
    if field in ALLOWED and value not in {e.value for e in ALLOWED[field]}:
        raise ValueError(f"{value!r} is not a valid {field}; choose from "
                         f"{', '.join(e.value for e in ALLOWED[field])}")
    return value


def current_value(conn, domain: str, field: str):
    record = db.get_result(conn, domain, "enrich")
    if record is None:
        raise ValueError(f"no enriched record for {domain}")
    return record["fields"][field]["value"]


def save_override(conn, domain: str, field: str, value: str, note: str) -> None:
    conn.execute(
        "INSERT INTO overrides (domain, field, value, note, created_at) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(domain, field) DO UPDATE SET value = excluded.value, note = excluded.note, "
        "created_at = excluded.created_at",
        (domain, field, value, note, db.now_iso()),
    )
