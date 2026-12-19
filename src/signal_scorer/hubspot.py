"""Sync scored accounts into HubSpot's free CRM as Company records.

Idempotency: every company we write carries `ss_domain_key` (our normalized domain), a
property created with hasUniqueValue=true. Batch upsert matches on it, so a rerun updates
the same records instead of creating new ones. We don't find records with the search API
first: search is indexed with a delay ("may take a few moments" per HubSpot's docs), so a
second run soon after the first could miss fresh records and create duplicates.
"""
import json
from datetime import datetime, timezone
from pathlib import Path

import httpx
from tenacity import Retrying, retry_if_exception_type, stop_after_attempt, wait_exponential

from . import db
from .conflicts import (SCORE_FIELDS, TIER_RANK, caveats, downgrade_to_hold, headcount_conflict,
                        protect_edited_scores, same)
from .errors import RetryableStatus
from .heldout import test_set_domains
from .ingest import normalize_domain

API = "https://api.hubapi.com"
GROUP = {"name": "signal_scorer", "label": "Signal Scorer", "displayOrder": -1}
PROPERTIES = [
    {"name": "ss_domain_key", "label": "Signal Scorer domain key", "type": "string", "fieldType": "text",
     "hasUniqueValue": True,
     "description": "Normalized domain. Unique; signal-scorer matches records on it so reruns never duplicate."},
    {"name": "signal_score", "label": "Signal score", "type": "number", "fieldType": "number",
     "description": "0-100 ICP score from signal-scorer."},
    {"name": "tier", "label": "Signal tier", "type": "enumeration", "fieldType": "select",
     "description": "A/B/C, or DQ if disqualified.",
     "options": [{"label": t, "value": t, "displayOrder": i, "hidden": False}
                 for i, t in enumerate(["A", "B", "C", "DQ"])]},
    {"name": "score_reasons", "label": "Score reasons", "type": "string", "fieldType": "textarea",
     "description": "One line per point added, e.g. '+15: hiring 6 GTM roles'."},
    {"name": "last_enriched_at", "label": "Last enriched at", "type": "datetime", "fieldType": "date",
     "description": "When signal-scorer last enriched this account."},
]
BUILTIN_FIELDS = ("domain", "name")  # HubSpot's own fields that we ever send
READ_FIELDS = ["ss_domain_key", *BUILTIN_FIELDS, *SCORE_FIELDS, "last_enriched_at", "numberofemployees"]


class SyncError(Exception):
    """Something we must not work around (wrong property type, missing scope, bad token)."""


class HubSpot:
    def __init__(self, token: str, transport: httpx.BaseTransport | None = None,
                 backoff_seconds: float = 1.0, max_attempts: int = 4):
        self.client = httpx.Client(base_url=API, timeout=30, transport=transport,
                                   headers={"Authorization": f"Bearer {token}"})
        self.backoff, self.max_attempts = backoff_seconds, max_attempts

    def request(self, method: str, path: str, **kwargs) -> httpx.Response:
        """Retries 429 and 5xx with exponential backoff (private apps get ~100 requests per
        10 seconds on free accounts). Other errors come back to the caller to judge."""
        for attempt in Retrying(stop=stop_after_attempt(self.max_attempts),
                                wait=wait_exponential(multiplier=self.backoff, max=20),
                                retry=retry_if_exception_type((httpx.TransportError, RetryableStatus)),
                                reraise=True):
            with attempt:
                r = self.client.request(method, path, **kwargs)
                if r.status_code == 429 or r.status_code >= 500:
                    raise RetryableStatus(r.status_code, path)
                if r.status_code in (401, 403):
                    raise SyncError(f"HubSpot refused {method} {path} (HTTP {r.status_code}): check the token "
                                    f"and its scopes. {r.text[:300]}")
                return r

    # --- schema ---------------------------------------------------------------------

    def ensure_group(self) -> str:
        r = self.request("GET", f"/crm/v3/properties/companies/groups/{GROUP['name']}")
        if r.status_code == 200:
            return "exists"
        if r.status_code != 404:
            raise SyncError(f"reading property group: HTTP {r.status_code} {r.text[:300]}")
        r = self.request("POST", "/crm/v3/properties/companies/groups", json=GROUP)
        if r.status_code in (200, 201):
            return "created"
        raise SyncError(f"creating property group: HTTP {r.status_code} {r.text[:300]}")

    def ensure_property(self, spec: dict) -> str:
        """'exists' or 'created'. An existing property with a different type, or our key
        without the unique flag, is an error: upserts would misbehave, and uniqueness
        can't be added to a property after it's created."""
        r = self.request("GET", f"/crm/v3/properties/companies/{spec['name']}")
        if r.status_code == 200:
            check_existing(spec, r.json())
            return "exists"
        if r.status_code != 404:
            raise SyncError(f"reading property {spec['name']}: HTTP {r.status_code} {r.text[:300]}")
        r = self.request("POST", "/crm/v3/properties/companies", json={**spec, "groupName": GROUP["name"]})
        if r.status_code in (200, 201):
            return "created"
        raise SyncError(f"creating property {spec['name']}: HTTP {r.status_code} {r.text[:300]}")

    # --- records ----------------------------------------------------------------------

    def upsert(self, inputs: list[dict]) -> dict:
        """One batch. Returns {'results': [...], 'errors': [...]} (HTTP 207 = partial)."""
        r = self.request("POST", "/crm/v3/objects/companies/batch/upsert", json={"inputs": inputs})
        if r.status_code not in (200, 207):
            raise SyncError(f"batch upsert: HTTP {r.status_code} {r.text[:500]}")
        body = r.json()
        return {"results": body.get("results", []), "errors": body.get("errors", [])}

    def batch_update(self, inputs: list[dict]) -> dict:
        """Set properties on existing records by HubSpot ID (used to adopt them)."""
        results, errors = [], []
        for i in range(0, len(inputs), 100):
            r = self.request("POST", "/crm/v3/objects/companies/batch/update", json={"inputs": inputs[i:i + 100]})
            if r.status_code not in (200, 207):
                raise SyncError(f"batch update: HTTP {r.status_code} {r.text[:500]}")
            body = r.json()
            results += body.get("results", [])
            errors += body.get("errors", [])
        return {"results": results, "errors": errors}

    def all_companies(self, properties: list[str], history: tuple[str, ...] = ()) -> list[dict]:
        """Every company via the list endpoint (not search), which reads the database
        directly, so it's the right way to count duplicates right after a write. `history` also
        returns who last wrote those properties (HubSpot then allows 50 per page, not 100)."""
        out, after = [], None
        while True:
            params = {"limit": 50 if history else 100, "properties": ",".join(properties)}
            if history:
                params["propertiesWithHistory"] = ",".join(history)
            if after:
                params["after"] = after
            r = self.request("GET", "/crm/v3/objects/companies", params=params)
            if r.status_code != 200:
                raise SyncError(f"listing companies: HTTP {r.status_code} {r.text[:300]}")
            body = r.json()
            out += body.get("results", [])
            after = body.get("paging", {}).get("next", {}).get("after")
            if not after:
                return out


def check_existing(spec: dict, found: dict) -> None:
    for key in ("type", "fieldType"):
        if found.get(key) != spec[key]:
            raise SyncError(f"property {spec['name']} already exists with {key}={found.get(key)!r}, "
                            f"expected {spec[key]!r}. Rename or delete it in HubSpot, then rerun.")
    if spec.get("hasUniqueValue") and not found.get("hasUniqueValue"):
        raise SyncError(f"property {spec['name']} exists but is not unique. Uniqueness can't be added "
                        "later; delete the property in HubSpot so it can be recreated as unique.")
    if spec["type"] == "enumeration":
        missing = {o["value"] for o in spec["options"]} - {o["value"] for o in found.get("options", [])}
        if missing:
            raise SyncError(f"property {spec['name']} is missing options {sorted(missing)}")


# --- building the payload ---------------------------------------------------------------

def hubspot_datetime(iso: str) -> str:
    """Our timestamps -> HubSpot's UTC form, e.g. 2026-11-13T17:43:46.000Z."""
    return datetime.fromisoformat(iso).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def build_inputs(conn, min_tier: str = "DQ", threshold: float = 0.7) -> list[dict]:
    """One upsert input per scored account at or above min_tier. We send only fields we
    own, plus domain, and name only if the input CSV gave one, so a name a rep typed into
    HubSpot is never replaced by a bare domain."""
    inputs = []
    held_out = test_set_domains()  # the labeled test set never leaves this machine
    rows = conn.execute("SELECT r.domain, r.updated_at, a.company_name FROM results r "
                        "JOIN accounts a ON a.domain = r.domain WHERE r.stage = 'enrich' ORDER BY r.domain")
    for row in rows:
        if row["domain"] in held_out:
            continue
        scored = db.get_result(conn, row["domain"], "score")
        if not scored or TIER_RANK[scored["tier"]] > TIER_RANK[min_tier]:
            continue
        notes = caveats(conn, row["domain"], threshold)
        props = {
            "ss_domain_key": row["domain"],
            "domain": row["domain"],
            "signal_score": str(scored["score"]),
            "tier": scored["tier"],
            "score_reasons": "\n".join(scored["reasons"] + (["Check before relying on this:"] if notes else [])
                                       + [f"- {n}" for n in notes]) + ("\n(provisional: some inputs unknown)"
                                                             if scored["provisional"] else ""),
            "last_enriched_at": hubspot_datetime(row["updated_at"]),
        }
        if row["company_name"]:
            props["name"] = row["company_name"]
        inputs.append({"idProperty": "ss_domain_key", "id": row["domain"], "properties": props})
    return inputs


def plan_adoption(companies: list[dict], domains: list[str]) -> dict[str, dict]:
    """Decide, per domain we're about to sync, what to do about records already in HubSpot.

      keyed      a record already carries our ss_domain_key -> upsert updates it
      adopt      exactly 1 record without our key has this domain -> stamp our key on it first
      ambiguous  2+ such records -> write nothing; a person must pick or merge them
      create     no record has this domain -> upsert creates one

    HubSpot's own domain field is normalized the same way as our input ("https://www.
    Retool.com/" -> "retool.com"), so a hand-typed record still matches.
    """
    keyed, unkeyed, by_id = {}, {}, {}
    for c in companies:
        p = c.get("properties", {})
        by_id[c["id"]] = c
        if p.get("ss_domain_key"):
            keyed.setdefault(p["ss_domain_key"], []).append(c["id"])
        else:
            d = normalize_domain(p.get("domain"))
            if d:
                unkeyed.setdefault(d, []).append(c["id"])
    plan = {}
    for d in domains:
        if d in keyed:
            plan[d] = {"action": "keyed", "ids": keyed[d]}
        else:
            ids = unkeyed.get(d, [])
            plan[d] = {"action": {0: "create", 1: "adopt"}.get(len(ids), "ambiguous"), "ids": ids}
        if plan[d]["action"] in ("keyed", "adopt"):
            record = by_id[plan[d]["ids"][0]]
            plan[d]["existing"] = record.get("properties", {})
            plan[d]["history"] = record.get("propertiesWithHistory", {})
    return plan


def protect_builtin_fields(properties: dict, existing: dict) -> tuple[dict, list[str]]:
    """On a record that already exists, fill a HubSpot built-in field (domain, name) only
    if it's empty. A value a person typed is theirs: the live adopt test showed our upsert
    rewriting a rep's "www.linear.app" to "linear.app"."""
    kept = [f for f in BUILTIN_FIELDS if f in properties and (existing.get(f) or "").strip()]
    return {k: v for k, v in properties.items() if k not in kept}, kept


def check_against_crm(conn, item: dict, found: dict) -> dict:
    """Everything that can stop or trim a write to a record that already exists. Changes
    item["properties"] to what is safe to send, and says what was left out and why."""
    existing, domain = found["existing"], item["id"]
    item["properties"], kept = protect_builtin_fields(item["properties"], existing)
    item["properties"], conflicts = protect_edited_scores(item["properties"], existing, found["history"])
    kept_fields = kept + [c["field"] for c in conflicts]
    record = db.get_result(conn, domain, "enrich")
    conflicts += headcount_conflict(record["fields"]["employee_band"]["value"], existing)
    hold = downgrade_to_hold(conn, domain, item["properties"], existing)
    return {"kept_builtin": kept, "kept": kept_fields, "conflicts": conflicts + ([hold] if hold else []),
            "hold": hold is not None}


def changed_values(sent: dict, existing: dict) -> dict:
    """{field: [before, after]} for the values this write really changes. HubSpot returns
    our "...:52.000Z" as "...:52Z"; without evening that out, every rerun looks like a change."""
    def tidy(value):
        return str(value or "").replace(".000Z", "Z")
    return {k: [existing.get(k), v] for k, v in sent.items() if not same(tidy(existing.get(k)), tidy(v))}


def sync(conn, client: HubSpot | None, dry_run: bool, min_tier: str, out_dir: Path,
         batch_size: int = 100, threshold: float = 0.7) -> dict:
    """Ensure the schema, adopt matching records, then upsert in batches.

    A dry run makes no writes: with a token it still reads the schema and the existing
    companies, so it can show every adopt decision; without one it assumes an empty CRM.
    Either way the exact payload goes to out/hubspot_payload.json for inspection."""
    inputs = build_inputs(conn, min_tier, threshold)
    report = {"dry_run": dry_run, "accounts": len(inputs), "schema": {}, "adoption": {}, "created": 0,
              "updated": 0, "adopted": 0, "ambiguous": [], "failed": [], "hubspot_ids": {}, "kept_builtin": {},
              "conflicts": {}, "held": []}
    plan, checks = {}, {}

    if dry_run:
        for spec in [GROUP, *PROPERTIES]:
            if client is None:
                report["schema"][spec["name"]] = "would check, create if missing (no token: not checked)"
                continue
            r = client.request("GET", f"/crm/v3/properties/companies/{'groups/' if spec is GROUP else ''}{spec['name']}")
            if r.status_code == 200 and spec is not GROUP:
                check_existing(spec, r.json())
            report["schema"][spec["name"]] = "exists" if r.status_code == 200 else "would create"
    else:
        report["schema"][GROUP["name"]] = client.ensure_group()
        for spec in PROPERTIES:
            report["schema"][spec["name"]] = client.ensure_property(spec)

    # --- adopt: runs after the schema exists, because adopting writes ss_domain_key ----
    if client is not None:
        plan = plan_adoption(client.all_companies(READ_FIELDS, history=SCORE_FIELDS), [i["id"] for i in inputs])
        for item in inputs:
            d = item["id"]
            if "existing" not in plan[d]:
                continue
            checks[d] = check_against_crm(conn, item, plan[d])
            if checks[d]["kept_builtin"]:
                report["kept_builtin"][d] = checks[d]["kept_builtin"]
            if checks[d]["conflicts"]:
                report["conflicts"][d] = checks[d]["conflicts"]
        report["held"] = sorted(d for d, c in checks.items() if c["hold"])
        report["adoption"] = plan
        held_back = {d for d, p in plan.items() if p["action"] == "ambiguous"}  # never upserted
        report["ambiguous"] = sorted(held_back)
        to_adopt = [{"id": p["ids"][0], "properties": {"ss_domain_key": d}}
                    for d, p in plan.items() if p["action"] == "adopt"]
        if not dry_run:
            for d, p in plan.items():
                if p["action"] == "ambiguous":
                    db.set_review_item(conn, d, "ambiguous_crm_match", {"hubspot_ids": p["ids"]})
                else:
                    db.clear_review_item(conn, d, "ambiguous_crm_match")
                if d in report["conflicts"]:
                    db.set_review_item(conn, d, "crm_conflict", {"conflicts": report["conflicts"][d]})
                else:
                    db.clear_review_item(conn, d, "crm_conflict")
            if to_adopt:
                result = client.batch_update(to_adopt)
                report["adopted"] = len(result["results"])
                # A failed adopt must not fall through to upsert: that would create the
                # very duplicate this step exists to prevent.
                failed_ids = {i["id"] for i in to_adopt} - {r["id"] for r in result["results"]}
                held_back |= {i["properties"]["ss_domain_key"] for i in to_adopt if i["id"] in failed_ids}
                report["failed"] += [{"message": f"adopt failed: {e.get('message')}", "context": e.get("context")}
                                     for e in result["errors"]]
        held_back |= set(report["held"])
        inputs = [i for i in inputs if i["id"] not in held_back]

    batches = [inputs[i:i + batch_size] for i in range(0, len(inputs), batch_size)]
    if not dry_run:
        sent = {i["id"]: i["properties"] for i in inputs}
        for batch in batches:
            result = client.upsert(batch)
            for rec in result["results"]:
                key = rec["properties"].get("ss_domain_key")
                report["hubspot_ids"][key] = rec["id"]
                action = "created" if rec.get("new") else "updated"
                report[action] += 1
                changes = changed_values(sent[key], plan[key].get("existing", {}))
                if changes:  # a rerun that changes nothing must not bury the last real write
                    db.log_crm_write(conn, key, rec["id"], action, changes, checks.get(key, {}).get("kept", []))
            report["failed"] += [{"message": e.get("message"), "context": e.get("context")} for e in result["errors"]]

    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "hubspot_payload.json").write_text(
        json.dumps({"schema": report["schema"], "batches": batches}, indent=2), encoding="utf-8")
    return report


def find_duplicates(client: HubSpot) -> dict:
    """Companies sharing an ss_domain_key or a domain. Domains are normalized first:
    comparing raw text missed "retool.com" vs "www.retool.com" in the live adopt test."""
    by_key, by_domain = {}, {}
    for c in client.all_companies(["ss_domain_key", "domain"]):
        p = c.get("properties", {})
        if p.get("ss_domain_key"):
            by_key.setdefault(p["ss_domain_key"], []).append(c["id"])
        domain = normalize_domain(p.get("domain"))
        if domain:
            by_domain.setdefault(domain, []).append(c["id"])
    return {"by_ss_domain_key": {k: v for k, v in by_key.items() if len(v) > 1},
            "by_domain": {k: v for k, v in by_domain.items() if len(v) > 1},
            "companies_with_domain": sum(len(v) for v in by_domain.values())}
