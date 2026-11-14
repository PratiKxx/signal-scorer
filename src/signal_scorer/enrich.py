"""Stage: merge every source into one enriched record, one field at a time.

Each field has an ordered list of sources. The first source that has a value wins, and
the record says which one won and why the earlier ones didn't, so any value can be traced
back to where it came from. A human correction always comes first.
"""
from . import db

# Free, deterministic sources go before the LLM. Most fields have no free source that
# yields our fixed categories, so for those it's just human -> LLM.
CHAINS = {
    "industry": ["human", "llm"],
    "employee_band": ["human", "llm"],
    "business_model": ["human", "llm"],
    "description": ["human", "homepage_meta", "llm"],
}


def from_human(field: str, overrides: dict, **_) -> tuple[dict | None, str]:
    if field not in overrides:
        return None, "no correction"
    o = overrides[field]
    return {"value": o["value"], "confidence": 1.0, "evidence": o["note"] or "corrected by reviewer"}, "ok"


def from_homepage_meta(field: str, home: dict | None, **_) -> tuple[dict | None, str]:
    """The site's own meta description. Confidence 0.9, not 1.0: it's marketing copy
    written by the company, accurate about what they sell but sometimes vague."""
    meta = (home or {}).get("meta_description")
    if field != "description" or not meta:
        return None, "no meta description"
    return {"value": meta, "confidence": 0.9, "evidence": meta}, "ok"


def from_llm(field: str, research: dict | None, **_) -> tuple[dict | None, str]:
    if not research:
        return None, "research stage has no result"
    f = research["fields"][field]
    if f["outcome"] != "ok":
        return None, f["outcome"]  # e.g. evidence_not_found
    return {"value": f["value"], "confidence": f["confidence"], "evidence": f["evidence"]}, "ok"


SOURCES = {"human": from_human, "homepage_meta": from_homepage_meta, "llm": from_llm}


def resolve(field: str, chain: list[str], **inputs) -> dict:
    tried = []
    for source in chain:
        candidate, reason = SOURCES[source](field, **inputs)
        tried.append(f"{source}: {reason}")
        if candidate is not None:
            return {**candidate, "source": source, "tried": tried}
    return {"value": None, "confidence": 0.0, "evidence": None, "source": None, "tried": tried}


def signals_from(hiring: dict | None, tech: dict | None) -> dict:
    """The deterministic signals, flattened for scoring. None means unknown, not zero."""
    buckets = (hiring or {}).get("roles_by_bucket") or {}
    return {
        "ats": (hiring or {}).get("ats"),
        "hiring_confidence": (hiring or {}).get("confidence", 0.0),
        "open_roles": (hiring or {}).get("total_roles"),
        "roles_by_bucket": buckets or None,
        "job_tool_mentions": (hiring or {}).get("tool_mentions") or {},
        "homepage_tools": [t["name"] for t in (tech or {}).get("tools", [])] if tech else None,
    }


def build_record(conn, domain: str, company_name: str | None, overrides: dict) -> dict:
    """The enriched record from stored stage results. The eval calls this with
    overrides={} to get what the machine alone produced."""
    inputs = {"overrides": overrides,
              "home": db.get_result(conn, domain, "homepage"),
              "research": db.get_result(conn, domain, "research")}
    fields = {name: resolve(name, chain, **inputs) for name, chain in CHAINS.items()}
    signals = signals_from(db.get_result(conn, domain, "hiring"), db.get_result(conn, domain, "techstack"))
    return {"domain": domain, "company_name": company_name, "fields": fields, "signals": signals}


async def enrich_account(account, ctx) -> dict:
    return build_record(ctx.conn, account.domain, account.company_name,
                        db.get_overrides(ctx.conn, account.domain))
