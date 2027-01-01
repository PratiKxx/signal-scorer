# signal-scorer

An open-source, signal-based account scoring and enrichment pipeline: a small, transparent
"mini-Clay". Give it a CSV of company domains. It finds public buying signals (open GTM
roles, the marketing and sales tools on the homepage), has Claude extract firmographics
**only where it can quote the source**, scores every account against an ICP you define in
YAML with a plain-English reason for every point, sends low-confidence fields to a human
review queue, and upserts the results into HubSpot's free CRM without ever creating a
duplicate.

Accuracy will be measured against 84 hand-labeled accounts held out from all tuning.
**Labeling is in progress, so no accuracy number is claimed yet.**

## Architecture

```mermaid
flowchart LR
    CSV[accounts.csv] --> I[ingest<br/>normalize + dedupe]
    I --> H[homepage<br/>fetch]
    I --> J[hiring<br/>Greenhouse / Lever / Ashby]
    H --> T[techstack<br/>41 signatures]
    H --> R[research<br/>Claude, quotes required]
    J --> R
    T --> R
    R --> E[enrich<br/>human > meta tag > LLM]
    J --> E
    T --> E
    O[(review<br/>corrections)] --> E
    E --> S[score<br/>icp.yaml]
    S --> Q[review queue]
    Q --> O
    S --> HS[HubSpot<br/>adopt + upsert]
    S --> AL[alerts<br/>webhook to n8n] --> EM[email]
    S --> EV[evaluate<br/>vs hand labels]

    subgraph local [SQLite: data/signal_scorer.db]
      C[(HTTP cache)]
      L[(run log)]
      X[(stage results)]
    end
```

Every network call goes through one fetcher (`http.py`) that caches responses in SQLite,
respects robots.txt (RFC 9309, including Crawl-delay), rate-limits per host, sends a
descriptive User-Agent and retries 429/5xx with backoff. Every stage of every account is
logged as `ok`, `failed` or `skipped` with an error message. A failed stage never stops the
run, and `retry-failed` reruns exactly what didn't finish, plus the stages after it.

## Quickstart

```bash
pip install uv
uv sync
cp .env.example .env           # add ANTHROPIC_API_KEY and HUBSPOT_TOKEN
uv run signal-scorer run       # the 30 dev accounts in data/sample_accounts.csv
uv run signal-scorer scores    # ranked table with reasons -> out/scored_accounts.csv
uv run signal-scorer review list
uv run signal-scorer sync --dry-run
uv run pytest                  # no network: recorded fixtures and mocked APIs
```

| command | what it does |
|---|---|
| `run [--input CSV] [--limit N] [--refresh] [--max-spend USD] [--stages a,b]` | every stage (or the listed ones) for every account |
| `retry-failed [--max-spend USD]` | rerun stages whose last outcome was failed or skipped, and everything after them |
| `status [RUN_ID]` | counts per stage and status, and each non-ok item with its error |
| `show DOMAIN` | one enriched record: value, source, confidence, quote, and why earlier sources lost |
| `trace DOMAIN` | one account from input to HubSpot record: sources, unsure fields, score, what was written |
| `scores` | ranked accounts with reasons |
| `llm-report` | research outcomes per field, nulls by reason, cost per account |
| `review list` / `review approve DOMAIN FIELD` / `review correct DOMAIN FIELD VALUE` | the human-in-the-loop queue |
| `sync [--dry-run] [--min-tier A]` | adopt existing CRM records, then upsert into HubSpot |
| `notify [--dry-run]` | send score changes to the n8n webhook; `run` does this too, so it is mainly for retrying |
| `hubspot-check` | count HubSpot companies sharing a key or domain (should be 0) |
| `label` | blind labeling tool in your browser (see "How to label") |
| `evaluate` | accuracy vs `data/labels/ground_truth.csv` and the ATS slice -> `out/eval_report.md` |

Runtime settings are in `config/settings.yaml`, the ICP in `config/icp.yaml`, job-role and
tool rules in `config/hiring.yaml`, and tech signatures in `config/tech_signatures.yaml`.
Secrets live only in `.env`.

## How each stage works

**Hiring.** It guesses job-board tokens from the domain and company name across Greenhouse,
Lever and Ashby, but **trusts a guess only if the board names the company** (a board's
`company_name`, or a posting that mentions it). A guessed "front" board could belong to
anyone. Every ATS is checked, since the first match can
be a leftover board (one "General Interest Application") or a namesake company. If several boards
match, the careers page decides, or the busiest board wins at low confidence. Otherwise it scans careers pages for a board link: Sourcegraph's token is
`sourcegraph91`, which no guess would find. A Lever board that's empty is reported as "not
found", not "0 open roles", because an abandoned board would otherwise read as "not hiring".
Roles are bucketed by title (RevOps, sales, marketing, engineering). Tool mentions in
postings skip company template text: if the 40 characters around a mention repeat in
>= 40% of postings across >= 3 unrelated role families, it's boilerplate. Grafana's
customer list ("Salesforce ... rely on Grafana Labs") was in all 140 postings, so 140
"mentions" dropped to 30 real requirements.

**Tech stack.** Regex signatures for vendor scripts (HubSpot, Marketo, Segment, 6sense,
Qualified, ...), each detection stored with the matching snippet.

**Research.** Claude (`claude-opus-5-5`, low effort, configurable) gets the homepage text
plus our signals and returns schema-constrained JSON. The fields use the **same fixed
values as the labeling rubric**, and each one has a confidence and an exact quote. **No quote,
no value**: the quote must appear in the text we sent (case, whitespace and curly quotes
normalized), or the field is nulled, however confident the model was. Answers are cached
by a hash of model + evidence, so reruns cost nothing.

**Enrich.** An ordered source chain per field: human correction > homepage meta tag (for
the description) > LLM. The record says which source won and why earlier ones didn't, e.g.
`human: no correction -> llm: evidence_not_found`.

## How scoring works

Scoring is a pure, deterministic function of the enriched record and `config/icp.yaml`. The
LLM never scores. The example ICP is a revenue-intelligence vendor selling to B2B software
companies that are building their GTM team, with a sweet spot of 51-1000 employees.

| points | for |
|---|---|
| 20 / 12 | B2B / both business model |
| 10 | software company (any industry except hardware or other) |
| 15 + 10 + 5 | any open GTM role; 5+ GTM roles; any RevOps role |
| 25 (12 as proxy) | 51-1000 employees; if headcount is unknown, 5-60 open roles at half weight, labeled "proxy" |
| 10 | Salesforce or HubSpot named in postings or on the homepage |
| 5 | already buys GTM tools (Outreach, 6sense, Clay, ...) |

- **Disqualifiers** (B2C, 1-10 employees, listed competitors) mean DQ with a score of 0.
- **Tier caps** from the rubric: not B2B software means at most C; missing GTM hiring *or* the right size means at most B; missing both means C. Without these, tool points let an account with no buying signal reach A.
- **Unknown is not no.** An unknown input earns nothing, but it never caps a tier; the score is marked *provisional* instead.
- The reasons always add up to the score:

```
A  87  cockroachlabs.com
       +20: B2B business model (llm, conf 0.90)
       +10: software company: data_ai (llm, conf 0.93)
       +15: hiring 6 GTM role(s) (3 sales, 1 RevOps, 2 marketing) on greenhouse
       +10: 5+ open GTM roles: team is scaling
       +5: hiring 1 RevOps role(s)
       +12: size proxy: 13 open roles suggests mid-size (headcount unknown)
       +10: uses Salesforce
       +5: already buys GTM tools: Clay
```

## Review queue

Every field with confidence below `review_threshold` (0.7), plus any ambiguous CRM match,
goes to `out/review_queue.csv`, with the best-tier accounts first. `review approve` locks a value
in. `review correct` replaces it (only with values from the fixed lists) and re-scores the
account immediately with no LLM call. Corrections override the model on every later run.
The model's original answer is kept, so the eval still measures the machine.

## HubSpot sync

**Auth.** New HubSpot accounts can no longer create private apps. Use a **service key**
(Development > Keys > Service keys) with `crm.objects.companies.read/write` and
`crm.schemas.companies.read/write`. It's sent as `Authorization: Bearer pat-...`, the same
as the old private-app token, and works on free accounts.

**Schema.** On first run the sync creates a `signal_scorer` property group and the
properties `ss_domain_key` (unique), `signal_score`, `tier`, `score_reasons` and
`last_enriched_at`. If one already exists with the wrong type, or `ss_domain_key` exists
without the unique flag (which can't be added later), the sync stops instead of working
around it.

**Idempotency.** Records are written with HubSpot's native batch upsert keyed on
`ss_domain_key`. HubSpot's built-in `domain` property isn't unique (`hasUniqueValue=false`,
checked live), so it can't be the key. We don't search before writing, because search lags
behind writes. Measured on a free portal on 2026-11-13 (`scripts/hubspot_live_test.py`):

| step | result |
|---|---|
| sync 1 | 30 companies created |
| search immediately after | **0 of 30 visible** |
| sync 2, 1.5 s later | **0 created, 30 updated, same record IDs** |
| search sees all 30 | between 9.2 s and 11.4 s after sync 1 |
| duplicate check via the list endpoint | none |

A search-then-create rerun inside those ~10 seconds would have created 30 duplicates.

**Adopting existing records.** Companies a rep created by hand have no `ss_domain_key`.
Before upserting, the sync reads every company through the list endpoint (not search) and
compares HubSpot's `domain` with ours after the same normalization (`https://www.Retool.com/`
becomes `retool.com`):

| existing records with this domain and no key | action |
|---|---|
| 0 | create as usual |
| 1 | stamp `ss_domain_key` on it, then upsert (it's updated, not duplicated) |
| 2+ | write nothing; review queue item `ambiguous_crm_match` with the record IDs. Merge them in HubSpot and rerun |

If stamping the key fails, that account is held back rather than upserted, since an upsert
would create exactly the duplicate this step prevents. `sync --dry-run` prints every decision
without writing.

**Fields a person typed are theirs.** On any record that already exists (adopted, or created
by an earlier sync), HubSpot's built-in fields (`domain`, `name`) are filled only if they're
empty, never overwritten. New records get every field.

**No silent bad writes.** Before each write the sync compares with what HubSpot has now:

| situation | what happens |
|---|---|
| a person changed `tier`, `signal_score` or `score_reasons` | their value is kept; `crm_conflict` review item shows both. Clear the field in HubSpot to accept ours |
| the tier would drop and a source returned no data | the whole write is held and sent to review (except DQ, which needs a positive fact) |
| HubSpot's employee count disagrees with our band, or fills a gap | sent to review; we never write headcount |
| a source failed, or a scored field is missing or below 0.7 confidence | written, with "Check before relying on this" listing each problem in `score_reasons` |

"A person changed it" comes from HubSpot's own property history: API writes are recorded as
`INTEGRATION`, edits in the UI as `CRM_UI`. A value with no history is treated as a
person's. Every real change is logged locally with before and after values, and
`signal-scorer trace <domain>` shows one account from input to HubSpot record.
A 3-minute walkthrough is in [docs/demo_script.md](docs/demo_script.md).

Live test, 2026-11-13: three companies were created by hand in HubSpot, then `sync` was run.

| hand-made records | decision | result |
|---|---|---|
| Linear, domain `www.linear.app` | adopt | same record ID kept, `ss_domain_key=linear.app` stamped, scored A 87 |
| Retool `retool.com` + Retool Inc `www.retool.com` | ambiguous | both untouched; review queue: `ambiguous_crm_match 366630724293, 366638635746` |

Then the two Retool records were merged by hand in HubSpot and `sync` was rerun. It adopted
the merged record (`366632163014`; key stamped, scored, name and domain left as typed) and
cleared the review item. Nothing was created, and `hubspot-check` found no duplicates.

Companies created in the first run: 0. The portal went from 34 records to 34. A second sync found Linear
`keyed` and again created nothing. The test also caught a bug: `hubspot-check` compared raw
domain text and missed `retool.com` vs `www.retool.com`; it now normalizes, the same as adopt.

## Score-change alerts (n8n)

When an account's score or tier changes, signal-scorer posts the old and new score to a
webhook, and the n8n workflow in `n8n/score_change_alert.json` emails it, with the reasons
that were added or dropped. It's off until `ALERT_WEBHOOK_URL` is set. The workflow answers
only after its email is sent, so a failed alert stays pending and goes out with the next
run. Setup is in [n8n/README.md](n8n/README.md).

## Evaluation design

- **Fixed labels.** `docs/labeling_rubric.md` fixes 15 industries, 5 employee bands,
  B2B/B2C/both, the ATS, and a tier, with tie-break rules. The LLM schema uses the same
  values (a test fails if they drift), so accuracy is an exact match, not an opinion.
- **Held-out test set.** The 30 dev accounts (`data/sample_accounts.csv`) are where
  signatures, rules, the ICP and prompts were tuned. The 84 test accounts
  (`data/labels/ground_truth.csv`) were never tuned on, are being labeled blind from a template
  showing no pipeline output, and are hidden from every display command and never synced.
- **A random ATS slice.** Because the test set was sourced from companies known to use
  Greenhouse or Lever, 30 more B2B domains were drawn at random from the Y Combinator
  directory (seeded, reproducible; see `docs/ats_slice.md`) to be labeled for ATS only, blind.
  The report shows ATS detection on both sets.
- **Machine only.** The eval rebuilds each record with no review corrections.
- **Uncertainty.** Every rate has a 95% Wilson interval. At n ~ 84 that's roughly
  +/-10 points around 50%.
- **Reported.** Accuracy (null counted as wrong) and accuracy when answered; null rate split
  into "model abstained" versus "our evidence check nulled it", and whether each discarded
  answer was actually right; wrong-answer rate; ATS-not-found rate; tier agreement (exact
  and within one tier); confusion matrices for tier and employee band; LLM cost per account.

## How to label

```bash
uv run signal-scorer label
```

This opens a one-page tool in your browser:
1. Pick the file in the dropdown: the **test set** (84 accounts, all fields) or the **ATS slice** (30 accounts, ATS only).
2. You see one domain at a time, with buttons for its homepage, `/careers`, a LinkedIn company search and a Google search for "<name> careers".
3. Every field is a dropdown with exactly the rubric's values plus `unsure`. Use `unsure` when you looked and couldn't tell, rather than guessing. The rubric's definition for each field sits next to it.
4. Each answer is saved to the CSV the moment you change it, so you can stop anytime. **Back**, **Next** and **Jump to first unlabeled** move between rows, and the bar shows progress (e.g. 23/84).

The tool reads only the label CSV and `docs/labeling_rubric.md`. A test proves it never loads the database, `out/`, HubSpot or any pipeline code, so what you see can't anchor your labels. When you're done, run `uv run signal-scorer evaluate`.

## Results

**Pending labels.** `evaluate` runs once the 84 test accounts and the 30-account ATS slice
are hand-labeled. No accuracy number is claimed until then.

## Cost

Measured on the 30 dev accounts (27 with a readable homepage), `claude-opus-5-5` at low
effort: **$0.0294 per account, about $2.94 per 100 accounts** (~6,000 input and ~270 output
tokens each). Job boards, homepages and HubSpot's free CRM cost nothing. Reruns reuse stored
answers and cost $0. A per-run spend cap (`max_spend_usd`, default $2, overridable with
`--max-spend`) reserves each call's worst-case cost before sending it.

## Things that broke while building it (and the tests that now guard them)

- Python's `urllib.robotparser` read Fivetran's `Disallow: /?` as `Disallow: /` and blocked the whole site; replaced with `protego`.
- Job-posting template text inflated tool counts (Intercom: 115/115 "Salesforce", because it's Salesforce-owned).
- The spend cap stopped a live run at $0.58 of $2: queued calls held worst-case reservations while waiting for an API slot.
- Tool points let an account with no GTM hiring reach tier A; fixed with rubric-based tier caps.
- `retry-failed` replayed cached 403s instead of retrying.

## Limitations

- **Bot protection.** Some homepages return 403/429 to an honest User-Agent (3 of 30 dev accounts). We don't spoof a browser, so those accounts get no tech stack or research and are scored *provisional*.
- **Headcount is rarely public.** No dev-set homepage stated a headcount, so `employee_band` is almost always null and size comes from the open-roles proxy, which is a heuristic tuned on 30 accounts.
- **JavaScript-rendered pages.** Careers pages and tools loaded after the initial HTML (often via Google Tag Manager) aren't seen. "Not detected" never means "not used".
- **Three ATSs.** Workday, iCIMS and others are named when linked but not read. EU-hosted Greenhouse/Lever boards aren't queried.
- **The evidence check proves a quote exists, not that it supports the value.** A real quote can still be misread; the eval's wrong-answer rate measures that.
- **Subdomains are kept** (`app.foo.com` stays distinct from `foo.com`) because there's no public-suffix list; `foo.co.uk` would otherwise break.
- **Adopt reads every company** via the list endpoint. Fine for small and mid-size portals; very large CRMs would need a domain-filtered query, with search lag in mind. HubSpot's additional-domains field isn't checked.
- **Conflict checks have gaps.** Another integration's edits look like ours (`INTEGRATION`) and get overwritten, and an edit made in the seconds between our read and our write is missed. HubSpot's industry list differs from ours, so industry isn't compared.
- **Acquired companies.** Postings of companies now owned by a larger one (e.g. Salesforce) name the parent in role-specific wording that the template filter can't remove.
- **The test-set accounts were sourced from companies known to use Greenhouse or Lever**, which flatters ATS detection. The random ATS slice exists to measure that, but its frame (YC B2B startups) has its own lean toward modern ATSs, and n = 30 is small.
- **Small n.** 84 labels gives wide intervals; treat the results as an estimate, not a benchmark.

## Repository layout

```
config/           settings.yaml, icp.yaml, hiring.yaml, tech_signatures.yaml
data/             sample_accounts.csv (dev), labels/ground_truth.csv (test), labels/ats_slice.csv (ATS slice)
docs/             labeling_rubric.md, ats_slice.md, demo_script.md
scripts/          record_fixtures.py, hubspot_live_test.py, make_ats_slice.py
app/              label_app.py (the blind labeling page)
src/signal_scorer/
  ingest.py       domain normalization, dedupe
  http.py         cached, polite, retrying fetcher
  db.py           SQLite: cache, run log, results, overrides, review items
  pipeline.py     stages, run log, spend cap, retry
  homepage.py hiring.py techstack.py research.py enrich.py scoring.py
  review.py       queue + corrections
  hubspot.py      schema, adopt, upsert, duplicate check
  conflicts.py    checks before a CRM write: rep edits, missing sources, headcount
  alerts.py       score changes -> webhook (n8n), sent at least once
  trace.py        one account from domain to HubSpot record
  evaluate.py     metrics, Wilson intervals, report
  labeling.py     label-tool logic: reads only label CSVs + rubric
  heldout.py      keeps the test set and ATS slice out of sight and out of HubSpot
n8n/              the score-change email workflow, and how to set it up
tests/            231 tests, recorded fixtures, mocked Anthropic and HubSpot APIs
```

## License

MIT, see [LICENSE](LICENSE).
