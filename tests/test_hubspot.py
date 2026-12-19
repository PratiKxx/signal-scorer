"""HubSpot sync against a fake, stateful HubSpot (httpx.MockTransport). No network."""
import json
from types import SimpleNamespace

import httpx
import pytest

from signal_scorer import db, hubspot, review
from signal_scorer.hubspot import HubSpot, SyncError, build_inputs, find_duplicates, sync


class FakeHubSpot:
    """Just enough HubSpot: property groups, properties, batch upsert keyed on a unique
    property, and company listing with paging. Records every request."""

    def __init__(self):
        self.groups, self.props, self.companies, self.calls = {}, {}, {}, []
        self.next_id = 1000
        self.fail_next = []  # status codes to return before behaving normally
        self.reject_update_ids = set()
        self.history = {}  # company id -> {property: [{"sourceType": ...}]}, newest first

    def add_company(self, **properties) -> str:
        """A record someone made by hand in HubSpot: has a domain, no ss_domain_key."""
        cid = str(self.next_id)
        self.next_id += 1
        self.companies[cid] = {}
        self.edit_in_ui(cid, **properties)
        return cid

    def write(self, cid, properties, source) -> None:
        for name, value in properties.items():
            if self.companies[cid].get(name) != value:
                self.history.setdefault(cid, {}).setdefault(name, []).insert(0, {"value": value, "sourceType": source})
        self.companies[cid].update(properties)

    def edit_in_ui(self, cid, **properties) -> None:
        """A rep typing in HubSpot."""
        self.write(cid, properties, "CRM_UI")

    def handler(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        self.calls.append((method, path))
        if self.fail_next:
            return httpx.Response(self.fail_next.pop(0), json={"status": "error"})
        body = json.loads(request.content) if request.content else {}
        if path.startswith("/crm/v3/properties/companies/groups"):
            name = path.rsplit("/", 1)[-1]
            if method == "GET":
                return httpx.Response(200, json=self.groups[name]) if name in self.groups else httpx.Response(404)
            self.groups[body["name"]] = body
            return httpx.Response(201, json=body)
        if path.startswith("/crm/v3/properties/companies"):
            name = path.rsplit("/", 1)[-1]
            if method == "GET":
                return httpx.Response(200, json=self.props[name]) if name in self.props else httpx.Response(404)
            if body["name"] in self.props:
                return httpx.Response(409, json={"message": "exists"})
            self.props[body["name"]] = body
            return httpx.Response(201, json=body)
        if path == "/crm/v3/objects/companies/batch/upsert":
            results, errors = [], []
            for item in body["inputs"]:
                key_prop = item["idProperty"]
                if not self.props.get(key_prop, {}).get("hasUniqueValue"):
                    errors.append({"message": f"{key_prop} is not a unique property", "context": {"id": [item["id"]]}})
                    continue
                cid = next((i for i, c in self.companies.items() if c.get(key_prop) == item["id"]), None)
                is_new = cid is None
                if is_new:
                    cid = str(self.next_id)
                    self.next_id += 1
                    self.companies[cid] = {}
                self.write(cid, item["properties"], "INTEGRATION")
                results.append({"id": cid, "new": is_new, "properties": dict(self.companies[cid])})
            return httpx.Response(207 if errors else 200, json={"status": "COMPLETE", "results": results,
                                                                "errors": errors, "numErrors": len(errors)})
        if path == "/crm/v3/objects/companies/batch/update":
            results, errors = [], []
            for item in body["inputs"]:
                if item["id"] in self.companies and item["id"] not in self.reject_update_ids:
                    self.write(item["id"], item["properties"], "INTEGRATION")
                    results.append({"id": item["id"], "properties": dict(self.companies[item["id"]])})
                else:
                    errors.append({"message": f"cannot update {item['id']}", "context": {"ids": [item["id"]]}})
            return httpx.Response(207 if errors else 200, json={"results": results, "errors": errors})
        if path == "/crm/v3/objects/companies":
            ids = sorted(self.companies)
            start = int(request.url.params.get("after", 0))
            page = ids[start:start + 2]  # tiny pages so paging is exercised
            nxt = {"paging": {"next": {"after": str(start + 2)}}} if start + 2 < len(ids) else {}
            return httpx.Response(200, json={"results": [
                {"id": i, "properties": self.companies[i], "propertiesWithHistory": self.history.get(i, {})}
                for i in page], **nxt})
        return httpx.Response(404)


@pytest.fixture
def hs():
    fake = FakeHubSpot()
    return fake, HubSpot("pat-test", transport=httpx.MockTransport(fake.handler), backoff_seconds=0)


def seed(conn, accounts=(("gong.io", "Gong", "DQ", 0), ("cribl.io", "Cribl", "B", 70), ("netlify.com", None, "B", 67),
                         ("lattice.com", "Lattice", "C", 35))):
    for domain, name, tier, score in accounts:
        db.upsert_accounts(conn, [SimpleNamespace(domain=domain, company_name=name)])
        sure = {"value": "x", "confidence": 1.0, "evidence": "q", "source": "human", "tried": []}
        db.save_result(conn, domain, "enrich", {"domain": domain, "company_name": name,
                                                "fields": {f: sure for f in review.REVIEW_FIELDS}})
        db.save_result(conn, domain, "score", {"score": score, "tier": tier, "reasons": [f"+{score}: test"],
                                                "provisional": domain == "lattice.com"})


def test_first_sync_creates_schema_and_companies(conn, hs, tmp_path):
    fake, client = hs
    seed(conn)
    report = sync(conn, client, dry_run=False, min_tier="DQ", out_dir=tmp_path)
    assert report["schema"] == {"signal_scorer": "created", **{p["name"]: "created" for p in hubspot.PROPERTIES}}
    assert (report["created"], report["updated"], report["failed"]) == (4, 0, [])
    assert fake.props["ss_domain_key"]["hasUniqueValue"] is True
    assert fake.props["tier"]["groupName"] == "signal_scorer"


def test_rerun_updates_instead_of_duplicating(conn, hs, tmp_path):
    fake, client = hs
    seed(conn)
    sync(conn, client, dry_run=False, min_tier="DQ", out_dir=tmp_path)
    again = sync(conn, client, dry_run=False, min_tier="DQ", out_dir=tmp_path)
    assert again["schema"]["ss_domain_key"] == "exists"
    assert (again["created"], again["updated"]) == (0, 4)
    assert len(fake.companies) == 4
    dupes = find_duplicates(client)
    assert dupes["by_ss_domain_key"] == {} and dupes["by_domain"] == {}
    assert dupes["companies_with_domain"] == 4  # read across 2 pages


def test_changed_score_updates_the_same_record(conn, hs, tmp_path):
    fake, client = hs
    seed(conn)
    first = sync(conn, client, dry_run=False, min_tier="DQ", out_dir=tmp_path)
    db.save_result(conn, "cribl.io", "score", {"score": 95, "tier": "A", "reasons": ["+95: corrected"], "provisional": False})
    second = sync(conn, client, dry_run=False, min_tier="DQ", out_dir=tmp_path)
    cid = first["hubspot_ids"]["cribl.io"]
    assert second["hubspot_ids"]["cribl.io"] == cid
    assert (fake.companies[cid]["tier"], fake.companies[cid]["signal_score"]) == ("A", "95")


def test_dry_run_without_token_writes_payload_and_sends_nothing(conn, tmp_path):
    seed(conn)
    report = sync(conn, None, dry_run=True, min_tier="DQ", out_dir=tmp_path)
    payload = json.loads((tmp_path / "hubspot_payload.json").read_text())
    assert report["accounts"] == 4 and len(payload["batches"][0]) == 4
    assert payload["batches"][0][0]["idProperty"] == "ss_domain_key"


def test_dry_run_with_token_only_reads(conn, hs, tmp_path):
    fake, client = hs
    seed(conn)
    report = sync(conn, client, dry_run=True, min_tier="DQ", out_dir=tmp_path)
    assert {m for m, _ in fake.calls} == {"GET"}
    assert report["schema"]["ss_domain_key"] == "would create"
    assert fake.companies == {}


def test_existing_key_property_without_unique_flag_stops_the_sync(conn, hs, tmp_path):
    fake, client = hs
    seed(conn)
    fake.props["ss_domain_key"] = {"name": "ss_domain_key", "type": "string", "fieldType": "text", "hasUniqueValue": False}
    with pytest.raises(SyncError, match="not unique"):
        sync(conn, client, dry_run=False, min_tier="DQ", out_dir=tmp_path)
    assert fake.companies == {}


def test_existing_property_with_wrong_type_stops_the_sync(conn, hs, tmp_path):
    fake, client = hs
    seed(conn)
    fake.props["tier"] = {"name": "tier", "type": "string", "fieldType": "text"}
    with pytest.raises(SyncError, match="tier already exists with type='string'"):
        sync(conn, client, dry_run=False, min_tier="DQ", out_dir=tmp_path)


def test_rate_limit_is_retried(conn, hs, tmp_path):
    fake, client = hs
    seed(conn)
    fake.fail_next = [429, 503]
    assert sync(conn, client, dry_run=False, min_tier="DQ", out_dir=tmp_path)["created"] == 4


def test_bad_token_gives_a_clear_error(conn, hs, tmp_path):
    fake, client = hs
    seed(conn)
    fake.fail_next = [401]
    with pytest.raises(SyncError, match="check the token and its scopes"):
        sync(conn, client, dry_run=False, min_tier="DQ", out_dir=tmp_path)


def test_partial_batch_failure_is_reported_not_hidden(conn, hs, tmp_path):
    fake, client = hs
    seed(conn)
    client.ensure_group()
    for spec in hubspot.PROPERTIES:
        client.ensure_property(spec)
    fake.props["ss_domain_key"]["hasUniqueValue"] = False  # make the fake reject every item (HTTP 207)
    result = client.upsert(build_inputs(conn))
    assert len(result["errors"]) == 4 and "not a unique property" in result["errors"][0]["message"]


def test_min_tier_filters_and_payload_fields(conn):
    seed(conn)
    inputs = build_inputs(conn, min_tier="B")
    assert [i["id"] for i in inputs] == ["cribl.io", "netlify.com"]
    cribl, netlify = (i["properties"] for i in inputs)
    assert cribl["name"] == "Cribl" and "name" not in netlify  # never overwrite a name with a bare domain
    assert cribl["signal_score"] == "70" and cribl["ss_domain_key"] == "cribl.io"
    assert cribl["last_enriched_at"].endswith(".000Z")
    lattice = build_inputs(conn)[2]["properties"]
    assert lattice["score_reasons"].endswith("(provisional: some inputs unknown)")


# --- adopt: records that already exist in HubSpot without our key ---------------------

def test_plan_adoption_decisions():
    companies = [
        {"id": "1", "properties": {"domain": "https://www.Linear.app/", "ss_domain_key": None}},  # hand-typed
        {"id": "2", "properties": {"domain": "retool.com"}},
        {"id": "3", "properties": {"domain": "www.retool.com"}},
        {"id": "4", "properties": {"domain": "gong.io", "ss_domain_key": "gong.io"}},
        {"id": "5", "properties": {"domain": None}},
    ]
    plan = hubspot.plan_adoption(companies, ["linear.app", "retool.com", "gong.io", "new.com"])
    assert {d: {"action": p["action"], "ids": p["ids"]} for d, p in plan.items()} == {"linear.app": {"action": "adopt", "ids": ["1"]},
                    "retool.com": {"action": "ambiguous", "ids": ["2", "3"]},
                    "gong.io": {"action": "keyed", "ids": ["4"]},
                    "new.com": {"action": "create", "ids": []}}


def test_one_match_is_adopted_not_duplicated(conn, hs, tmp_path):
    fake, client = hs
    seed(conn)
    hand_made = fake.add_company(domain="www.cribl.io", name="Cribl (typed by a rep)")
    report = sync(conn, client, dry_run=False, min_tier="DQ", out_dir=tmp_path)
    assert report["adopted"] == 1 and report["hubspot_ids"]["cribl.io"] == hand_made
    assert (report["created"], report["updated"]) == (3, 1)
    assert len(fake.companies) == 4  # 1 adopted + 3 created, no second Cribl
    assert fake.companies[hand_made]["ss_domain_key"] == "cribl.io"
    assert fake.companies[hand_made]["tier"] == "B"


def test_two_matches_write_nothing_and_go_to_review(conn, hs, tmp_path):
    fake, client = hs
    seed(conn)
    a, b = fake.add_company(domain="cribl.io"), fake.add_company(domain="https://cribl.io/")
    report = sync(conn, client, dry_run=False, min_tier="DQ", out_dir=tmp_path)
    assert report["ambiguous"] == ["cribl.io"] and "cribl.io" not in report["hubspot_ids"]
    assert all("ss_domain_key" not in fake.companies[i] for i in (a, b))  # neither touched
    assert len(fake.companies) == 2 + 3                                     # others still synced
    rows = [r for r in review.build_queue(conn, 0.7) if r["field"] == "crm_match"]
    assert rows[0]["domain"] == "cribl.io" and rows[0]["why"] == "ambiguous_crm_match"
    assert rows[0]["value"] == f"{a}, {b}"


def test_after_the_duplicate_is_merged_the_rerun_adopts_and_clears_review(conn, hs, tmp_path):
    fake, client = hs
    seed(conn)
    a, b = fake.add_company(domain="cribl.io"), fake.add_company(domain="cribl.io")
    sync(conn, client, dry_run=False, min_tier="DQ", out_dir=tmp_path)
    del fake.companies[b]  # a person merged the two in HubSpot
    report = sync(conn, client, dry_run=False, min_tier="DQ", out_dir=tmp_path)
    assert (report["adoption"]["cribl.io"]["action"], report["adoption"]["cribl.io"]["ids"]) == ("adopt", [a])
    assert db.get_review_items(conn) == []


def test_no_match_creates(conn, hs, tmp_path):
    fake, client = hs
    seed(conn)
    fake.add_company(domain="unrelated.com")
    report = sync(conn, client, dry_run=False, min_tier="DQ", out_dir=tmp_path)
    assert report["adopted"] == 0 and report["created"] == 4


def test_dry_run_shows_adopt_decisions_without_writing(conn, hs, tmp_path):
    fake, client = hs
    seed(conn)
    one = fake.add_company(domain="cribl.io")
    fake.add_company(domain="lattice.com"), fake.add_company(domain="lattice.com")
    report = sync(conn, client, dry_run=True, min_tier="DQ", out_dir=tmp_path)
    assert (report["adoption"]["cribl.io"]["action"], report["adoption"]["cribl.io"]["ids"]) == ("adopt", [one])
    assert report["adoption"]["lattice.com"]["action"] == "ambiguous"
    assert {m for m, _ in fake.calls} == {"GET"}
    assert db.get_review_items(conn) == []  # a dry run doesn't touch the review queue either
    payload = json.loads((tmp_path / "hubspot_payload.json").read_text())
    assert "lattice.com" not in [i["id"] for i in payload["batches"][0]]


def test_failed_adopt_is_not_upserted(conn, hs, tmp_path):
    """If stamping the key fails, upserting would create the duplicate adopt exists to prevent."""
    fake, client = hs
    seed(conn)
    hand_made = fake.add_company(domain="cribl.io")
    fake.reject_update_ids = {hand_made}
    report = sync(conn, client, dry_run=False, min_tier="DQ", out_dir=tmp_path)
    assert "cribl.io" not in report["hubspot_ids"]
    assert sum(1 for c in fake.companies.values() if "cribl" in (c.get("domain") or "")) == 1
    assert report["failed"][0]["message"].startswith("adopt failed")


def test_duplicate_check_normalizes_domains(hs):
    """Regression (live adopt test): raw-text grouping missed retool.com vs www.retool.com."""
    fake, client = hs
    a, b = fake.add_company(domain="retool.com"), fake.add_company(domain="www.retool.com")
    assert find_duplicates(client)["by_domain"] == {"retool.com": [a, b]}


# --- built-in fields on records that already exist ------------------------------------

def test_adopted_record_keeps_the_values_a_person_typed(conn, hs, tmp_path):
    """Regression (live adopt test): the upsert rewrote a rep's www.linear.app to linear.app."""
    fake, client = hs
    seed(conn)
    hand_made = fake.add_company(domain="www.cribl.io", name="Cribl Inc. (typed by a rep)")
    report = sync(conn, client, dry_run=False, min_tier="DQ", out_dir=tmp_path)
    rec = fake.companies[hand_made]
    assert (rec["domain"], rec["name"]) == ("www.cribl.io", "Cribl Inc. (typed by a rep)")
    assert (rec["ss_domain_key"], rec["tier"], rec["signal_score"]) == ("cribl.io", "B", "70")  # ours still written
    assert report["kept_builtin"]["cribl.io"] == ["domain", "name"]


def test_empty_builtin_field_on_an_existing_record_is_filled(conn, hs, tmp_path):
    fake, client = hs
    seed(conn)
    hand_made = fake.add_company(domain="cribl.io", name="")
    sync(conn, client, dry_run=False, min_tier="DQ", out_dir=tmp_path)
    assert fake.companies[hand_made]["name"] == "Cribl"          # was empty -> filled
    assert fake.companies[hand_made]["domain"] == "cribl.io"     # was filled -> unchanged


def test_later_runs_also_leave_builtin_fields_alone(conn, hs, tmp_path):
    """Once adopted, the record is 'keyed', and the rule still applies on every rerun."""
    fake, client = hs
    seed(conn)
    hand_made = fake.add_company(domain="www.cribl.io", name="Cribl Inc.")
    sync(conn, client, dry_run=False, min_tier="DQ", out_dir=tmp_path)
    again = sync(conn, client, dry_run=False, min_tier="DQ", out_dir=tmp_path)
    assert again["adoption"]["cribl.io"]["action"] == "keyed"
    assert (fake.companies[hand_made]["domain"], fake.companies[hand_made]["name"]) == ("www.cribl.io", "Cribl Inc.")


def test_new_records_get_every_field(conn, hs, tmp_path):
    fake, client = hs
    seed(conn)
    report = sync(conn, client, dry_run=False, min_tier="DQ", out_dir=tmp_path)
    cid = report["hubspot_ids"]["cribl.io"]
    assert (fake.companies[cid]["domain"], fake.companies[cid]["name"]) == ("cribl.io", "Cribl")
    assert report["kept_builtin"] == {}
