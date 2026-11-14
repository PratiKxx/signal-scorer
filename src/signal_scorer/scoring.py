"""Stage: score an enriched account against config/icp.yaml.

Fully deterministic: the same record and the same icp.yaml always give the same score.
The LLM is not involved here. Every point added comes with a plain-English reason, and
the reasons always add up to the score, so any score can be explained line by line.
"""
import yaml

from . import db
from .config import ROOT

ICP_PATH = ROOT / "config" / "icp.yaml"


def load_icp(path=ICP_PATH) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def max_points(icp: dict) -> int:
    p = icp["points"]
    return (max(p["business_model"].values()) + p["software_industry"]
            + sum(p["gtm_hiring"].values()) + max(p["employee_band"].values())
            + p["crm_in_use"] + p["sales_stack"])


TIER_RANK = {"A": 0, "B": 1, "C": 2}
CHECK_LABELS = {"b2b": "B2B business model", "software": "software company",
                "gtm_hiring": "open GTM roles", "mid_size": "51-1000 employees (or size proxy)"}


def tier_for(score: int, icp: dict) -> str:
    for tier in ("A", "B"):
        if score >= icp["tiers"][tier]:
            return tier
    return "C"


def tier_cap(checks: dict[str, bool | None], icp: dict) -> tuple[str, list[str]]:
    """Best tier the must-haves allow, and which must-haves are known to be missing.
    None means unknown (e.g. homepage blocked): it doesn't cap the tier, because "we
    couldn't see it" isn't evidence it's absent. The score is marked provisional instead."""
    caps = icp["tier_caps"]
    missing_b = [c for c in caps["required_for_b"] if checks[c] is False]
    if missing_b:
        return "C", missing_b
    missing_a = [c for c in caps["required_for_a"] if checks[c] is False]
    return {0: "A", 1: "B"}.get(len(missing_a), "C"), missing_a


def score(record: dict, icp: dict) -> dict:
    """Return {score, tier, reasons, disqualified_by, unknown}.

    `unknown` lists inputs we had no value for. They earn no points, but they also aren't
    counted against the account, and the score is marked provisional so a reviewer knows
    filling them in could raise it.
    """
    f = {name: field["value"] for name, field in record["fields"].items()}
    s = record["signals"]
    p = icp["points"]
    reasons: list[tuple[int, str]] = []
    unknown: list[str] = []

    def src(name: str) -> str:
        field = record["fields"][name]
        return f"{field['source']}, conf {field['confidence']:.2f}"

    # --- disqualifiers: checked first, any one ends scoring ---------------------------
    dq = icp["disqualify"]
    disqualified_by = None
    if f["business_model"] in dq["business_models"]:
        disqualified_by = f"business model is {f['business_model']} ({src('business_model')})"
    elif f["employee_band"] in dq["employee_bands"]:
        disqualified_by = f"{f['employee_band']} employees ({src('employee_band')})"
    elif record["domain"] in dq["competitor_domains"]:
        disqualified_by = f"{record['domain']} is a listed competitor"
    if disqualified_by:
        return {"score": 0, "tier": "DQ", "reasons": [f"DQ: {disqualified_by}"],
                "disqualified_by": disqualified_by, "unknown": [], "provisional": False}

    # --- fit -------------------------------------------------------------------------
    bm = f["business_model"]
    if bm is None:
        unknown.append("business_model")
    elif bm in p["business_model"]:
        reasons.append((p["business_model"][bm], f"{bm} business model ({src('business_model')})"))

    industry = f["industry"]
    if industry is None:
        unknown.append("industry")
    elif industry not in p["not_software_industries"]:
        reasons.append((p["software_industry"], f"software company: {industry} ({src('industry')})"))

    # --- buying signal: GTM hiring ---------------------------------------------------
    buckets = s["roles_by_bucket"]
    if buckets is None:
        unknown.append("hiring")
    else:
        g = p["gtm_hiring"]
        gtm = buckets.get("sales", 0) + buckets.get("revops", 0) + buckets.get("marketing", 0)
        if gtm >= 1:
            reasons.append((g["any_gtm_role"], f"hiring {gtm} GTM role(s) "
                            f"({buckets.get('sales', 0)} sales, {buckets.get('revops', 0)} RevOps, "
                            f"{buckets.get('marketing', 0)} marketing) on {s['ats']}"))
        if gtm >= 5:
            reasons.append((g["five_plus_gtm_roles"], "5+ open GTM roles: team is scaling"))
        if buckets.get("revops", 0) >= 1:
            reasons.append((g["any_revops_role"], f"hiring {buckets['revops']} RevOps role(s)"))

    # --- size ------------------------------------------------------------------------
    band = f["employee_band"]
    proxy = p["size_proxy"]
    if band is not None:
        if band in p["employee_band"]:
            reasons.append((p["employee_band"][band], f"{band} employees ({src('employee_band')})"))
    elif proxy["enabled"] and s["open_roles"] is not None:
        roles = s["open_roles"]
        if proxy["min_open_roles"] <= roles <= proxy["max_open_roles"]:
            reasons.append((proxy["points"], f"size proxy: {roles} open roles suggests mid-size "
                                             "(headcount unknown)"))
        unknown.append("employee_band")
    else:
        unknown.append("employee_band")

    # --- tech ------------------------------------------------------------------------
    named = set(s["job_tool_mentions"]) | {
        tool for tool in p["crm_tools"] + p["sales_stack_tools"]
        for detected in (s["homepage_tools"] or []) if tool.lower() in detected.lower()}
    crm = sorted(t for t in p["crm_tools"] if t in named)
    if crm:
        reasons.append((p["crm_in_use"], f"uses {' + '.join(crm)}"))
    stack = sorted(t for t in p["sales_stack_tools"] if t in named)
    if stack:
        reasons.append((p["sales_stack"], f"already buys GTM tools: {', '.join(stack)}"))

    total = sum(points for points, _ in reasons)
    has_proxy = any(text.startswith("size proxy") for _, text in reasons)
    checks = {  # True / False / None (unknown)
        "b2b": None if bm is None else bm in ("B2B", "both"),
        "software": None if industry is None else industry not in p["not_software_industries"],
        "gtm_hiring": None if buckets is None else any("GTM role(s)" in text for _, text in reasons),
        "mid_size": (band in ("51-200", "201-1000") if band is not None
                     else True if has_proxy
                     else None if s["open_roles"] is None else False),
    }
    by_points = tier_for(total, icp)
    cap, missing = tier_cap(checks, icp)
    tier = by_points if TIER_RANK[by_points] >= TIER_RANK[cap] else cap
    lines = [f"+{points}: {text}" for points, text in reasons]
    if tier != by_points:
        lines.append(f"tier capped at {cap} (points alone give {by_points}): no "
                     + ", no ".join(CHECK_LABELS[m] for m in missing))
    return {
        "score": total,
        "tier": tier,
        "reasons": lines,
        "disqualified_by": None,
        "unknown": unknown,
        "provisional": bool({"business_model", "industry", "hiring"} & set(unknown)),
    }


async def score_account(account, ctx) -> dict:
    record = db.get_result(ctx.conn, account.domain, "enrich")
    return score(record, load_icp())
