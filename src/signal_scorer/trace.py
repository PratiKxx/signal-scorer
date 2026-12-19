"""Follow one account from raw domain to HubSpot record, on one screen.

The stages store everything, but spread over six tables. When someone asks "why does this
record say A?", this is the single answer, including what we weren't sure about.
"""
from . import db
from .conflicts import SOURCE_STAGES, caveats
from .review import REVIEW_FIELDS


def short(value, width: int = 90) -> str:
    text = " ".join(str(value).split())
    return text if len(text) <= width else text[:width - 3] + "..."


def stage_summary(stage: str, data: dict | None) -> str:
    if not data:
        return "no data"
    if stage == "homepage":
        return f"title: {data.get('title')}"
    if stage == "hiring":
        if data.get("roles_by_bucket") is None:
            return data["evidence"]
        return f"{data['total_roles']} open roles on {data['ats']} ({data['evidence']})"
    if stage == "techstack":
        return "tools: " + (", ".join(t["name"] for t in data["tools"]) or "none detected")
    got = [n for n, f in data["fields"].items() if f["outcome"] == "ok"]
    return f"answered with a quote: {', '.join(got) or 'nothing'}"


def trace(conn, domain: str, threshold: float) -> list[str]:
    account = conn.execute("SELECT company_name FROM accounts WHERE domain = ?", (domain,)).fetchone()
    record, scored = db.get_result(conn, domain, "enrich"), db.get_result(conn, domain, "score")
    if not account or not record or not scored:
        return [f"{domain} hasn't been scored yet. Run `signal-scorer run` first."]
    out = [f"1. INPUT     {domain}  ({account['company_name'] or 'no name given'})", "", "2. SOURCES"]
    for stage in SOURCE_STAGES:
        log = db.latest_log(conn, domain, stage)
        out.append(f"   [{log['status'] if log else 'not run':<7}] {stage:<10} "
                   f"{short(stage_summary(stage, db.get_result(conn, domain, stage)))}")
        if log and log["status"] != "ok":
            out.append(f"             why: {short(log['error'])}")

    out += ["", "3. FIELDS"]
    for name in REVIEW_FIELDS:
        f = record["fields"][name]
        flag = "  <-- UNSURE, sent to review" if f["confidence"] < threshold else ""
        out.append(f"   {name:<15} {short(f['value'] or '(no value)', 45):<45} conf {f['confidence']:.2f}{flag}")
        detail = f"quote: \"{short(f['evidence'])}\"" if f["evidence"] else " -> ".join(f["tried"])
        out.append(f"   {'':<15} {detail}")

    flag = "  (provisional)" if scored["provisional"] else ""
    out += ["", f"4. SCORE     {scored['tier']} {scored['score']}{flag}   computed from icp.yaml, not by the LLM"]
    out += [f"   {r}" for r in scored["reasons"]]
    notes = caveats(conn, domain, threshold)
    if notes:
        out += ["   Check before relying on this:"] + [f"   - {n}" for n in notes]

    out += ["", "5. HUBSPOT"]
    write = db.latest_crm_write(conn, domain)
    if write:
        out.append(f"   record {write['hubspot_id']}, {write['action']} {write['synced_at']}")
        for field, (before, after) in write["changes"].items():
            out.append(f"   wrote {field:<17} {short(before or '(empty)', 35)} -> {short(after, 45)}")
        if write["kept"]:
            out.append(f"   left alone (CRM already had a value): {', '.join(write['kept'])}")
    else:
        out.append("   no change recorded yet; run `signal-scorer sync`")
    for item in db.get_review_items(conn):
        if item["domain"] == domain:
            for c in item["detail"].get("conflicts", []):
                out.append(f"   CONFLICT {c['field']}: ours {short(c['ours'], 40)} | CRM {short(c['crm'], 40)} | {c['note']}")
            if item["kind"] == "ambiguous_crm_match":
                out.append(f"   NOT WRITTEN: several records have this domain: {item['detail']['hubspot_ids']}")
    return out
