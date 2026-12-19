"""Checks that run before a CRM write, so a bad write is never a silent one.

Two ways a sync quietly damages a CRM: it overwrites something a person changed, or it
writes a worse answer because a source was down that day. Both are caught here, left
unwritten, and sent to the review queue with both values side by side.
"""
from . import db

SCORE_FIELDS = ("signal_score", "tier", "score_reasons")  # ours, but a rep can still edit them
SCORED_INPUTS = ("industry", "employee_band", "business_model")
SOURCE_STAGES = ("homepage", "hiring", "techstack", "research")
TIER_RANK = {"A": 0, "B": 1, "C": 2, "DQ": 3}
HEADCOUNT_BANDS = ((10, "1-10"), (50, "11-50"), (200, "51-200"), (1000, "201-1000"))


def missed_sources(conn, domain: str) -> list[dict]:
    """Sources that gave us nothing on their latest try. `data_from` is the date of older
    data still in use, or None: scoring on last month's data and scoring on no data are
    different risks, so a reader needs to know which one it is."""
    missed = []
    for stage in SOURCE_STAGES:
        log = db.latest_log(conn, domain, stage)
        if log is None:
            continue
        if log["status"] != "ok":
            updated = db.result_updated_at(conn, domain, stage)
            missed.append({"stage": stage, "why": f"{log['status']}: {(log['error'] or '').removeprefix('StageError: ')}",
                           "data_from": updated[:10] if updated else None})
        elif stage == "hiring" and (db.get_result(conn, domain, stage) or {}).get("roles_by_bucket") is None:
            # The stage ran fine but found no readable job board: "ok" in the log, no data.
            missed.append({"stage": stage, "why": "no readable job board found", "data_from": None})
    return missed


def caveats(conn, domain: str, threshold: float) -> list[str]:
    """What a rep should know before trusting the score, written into HubSpot next to it.
    A score that rests on a 0.60-confidence field looks the same as a solid one otherwise."""
    lines = []
    for m in missed_sources(conn, domain):
        if "needs homepage" in m["why"]:
            continue  # only a knock-on of the homepage miss, which is already listed
        data = f"using data from {m['data_from']}" if m["data_from"] else "no data"
        lines.append(f"{m['stage']}: {m['why'][:100]} ({data})")
    record = db.get_result(conn, domain, "enrich")
    for name in SCORED_INPUTS:
        f = record["fields"][name]
        if f["value"] is None:
            lines.append(f"{name}: unknown")
        elif f["confidence"] < threshold:
            lines.append(f"{name}: {f['value']} is a low-confidence guess ({f['confidence']:.2f})")
    return lines


def edited_by_someone_else(field: str, history: dict) -> bool:
    """HubSpot keeps who wrote each value. API writes like ours are INTEGRATION; a person in
    the UI is CRM_UI. No history means we can't prove it's ours, so we leave it alone."""
    entries = history.get(field) or []
    return not entries or entries[0].get("sourceType") != "INTEGRATION"


def same(a, b) -> bool:
    """87 and 87.0 are the same score, however HubSpot chooses to print it."""
    try:
        return float(a) == float(b)
    except (TypeError, ValueError):
        return str(a or "").strip() == str(b or "").strip()


def protect_edited_scores(properties: dict, existing: dict, history: dict) -> tuple[dict, list[dict]]:
    """Drop any score field whose CRM value differs from ours and wasn't last written by an
    API. To accept our value, a person clears the field in HubSpot and syncs again."""
    conflicts = [{"field": f, "ours": properties[f], "crm": existing[f], "note": "edited in HubSpot; CRM value kept"}
                 for f in SCORE_FIELDS
                 if f in properties and existing.get(f) and not same(existing[f], properties[f])
                 and edited_by_someone_else(f, history)]
    edited = {c["field"] for c in conflicts}
    return {k: v for k, v in properties.items() if k not in edited}, conflicts


def band_for(headcount) -> str | None:
    """HubSpot stores a number, our rubric uses bands."""
    try:
        n = int(float(headcount))
    except (TypeError, ValueError):
        return None
    if n < 1:
        return None
    return next((band for top, band in HEADCOUNT_BANDS if n <= top), "1000+")


def headcount_conflict(our_band: str | None, existing: dict) -> list[dict]:
    """We never write headcount, but we do score on it. If the CRM disagrees, or knows a
    headcount we couldn't find, a person should decide which one the score uses."""
    crm_band = band_for(existing.get("numberofemployees"))
    if crm_band is None or crm_band == our_band:
        return []
    note = "CRM disagrees with our value" if our_band else "CRM has a value we couldn't find"
    return [{"field": "employee_band", "ours": our_band, "crm": crm_band,
             "note": f"{note} ({existing['numberofemployees']} employees); not used in the score until "
                     "you run `review correct`"}]


def downgrade_to_hold(conn, domain: str, properties: dict, existing: dict) -> dict | None:
    """A lower tier is only believable if we could see the account. If a source has no data
    now and the tier would drop, the likely cause is the miss, not the company. DQ is
    exempt: it needs a positive fact (B2C, competitor), so a miss can't cause it."""
    new, old = properties.get("tier"), existing.get("tier")
    if new in (None, "DQ") or old not in TIER_RANK or TIER_RANK[new] <= TIER_RANK[old]:
        return None
    blind = [m for m in missed_sources(conn, domain) if m["data_from"] is None]
    if not blind:
        return None
    return {"field": "tier", "ours": new, "crm": old,
            "note": "not written: lower tier while missing " + ", ".join(m["stage"] for m in blind)}
