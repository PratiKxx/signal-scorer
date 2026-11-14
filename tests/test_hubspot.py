"""HubSpot sync against a fake, stateful HubSpot (httpx.MockTransport). No network."""
import json
from types import SimpleNamespace

import httpx
import pytest

from signal_scorer import db, hubspot
from signal_scorer.hubspot import HubSpot, SyncError, build_inputs, find_duplicates, sync


class FakeHubSpot:
    """Just enough HubSpot: property groups, properties, batch upsert keyed on a unique
    property, and company listing with paging. Records every request."""

    def __init__(self):
        self.groups, self.props, self.companies, self.calls = {}, {}, {}, []
        self.next_id = 1000
        self.fail_next = []  # status codes to return before behaving normally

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
                self.companies[cid].update(item["properties"])
                results.append({"id": cid, "new": is_new, "properties": dict(self.companies[cid])})
            return httpx.Response(207 if errors else 200, json={"status": "COMPLETE", "results": results,
                                                                "errors": errors, "numErrors": len(errors)})
        if path == "/crm/v3/objects/companies":
            ids = sorted(self.companies)
            start = int(request.url.params.get("after", 0))
            page = ids[start:start + 2]  # tiny pages so paging is exercised
            nxt = {"paging": {"next": {"after": str(start + 2)}}} if start + 2 < len(ids) else {}
            return httpx.Response(200, json={"results": [{"id": i, "properties": self.companies[i]} for i in page], **nxt})
        return httpx.Response(404)


@pytest.fixture
def hs():
    fake = FakeHubSpot()
    return fake, HubSpot("pat-test", transport=httpx.MockTransport(fake.handler), backoff_seconds=0)


def seed(conn, accounts=(("gong.io", "Gong", "DQ", 0), ("cribl.io", "Cribl", "B", 70), ("netlify.com", None, "B", 67),
                         ("lattice.com", "Lattice", "C", 35))):
    for domain, name, tier, score in accounts:
        db.upsert_accounts(conn, [SimpleNamespace(domain=domain, company_name=name)])
        db.save_result(conn, domain, "enrich", {"domain": domain})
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
