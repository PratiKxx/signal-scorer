"""Command-line entry point. Commands only parse arguments and print; logic lives elsewhere.

Every command that displays pipeline output hides the held-out test set (the domains in
data/labels/ground_truth.csv) unless --include-test-set is passed, so labeling stays blind.
"""
import asyncio
import csv
import json
from pathlib import Path

import typer

from . import alerts, db, evaluate as evaluation, hubspot, ingest, pipeline, review
from .trace import trace as trace_lines
from .config import ROOT, load_settings, secret
from .heldout import ATS_SLICE, visible

app = typer.Typer(add_completion=False, no_args_is_help=True,
                  help="Signal-based account scoring and enrichment.")

MAX_SPEND = typer.Option(None, "--max-spend", help="Override max_spend_usd from settings.yaml for this run only")
INCLUDE_TEST = typer.Option(False, "--include-test-set",
                            help="Also show held-out test accounts (only once labeling is done)")


def _open(max_spend: float | None = None):
    settings = load_settings()
    if max_spend is not None:
        settings = settings.model_copy(update={"max_spend_usd": max_spend})
    return settings, db.connect(settings.db_file())


def _remember_scores(conn) -> None:
    """Before scores change, note the ones we'll compare with. Only if alerts are set up."""
    if secret("ALERT_WEBHOOK_URL"):
        alerts.remember_new(conn)


def _send_alerts(conn) -> bool:
    """Report score changes to the webhook. A failed alert is printed, never fatal: the
    scores are already saved, and the alert goes out again next time."""
    url = secret("ALERT_WEBHOOK_URL")
    if not url:
        return True
    try:
        sent = alerts.send(conn, url, secret("ALERT_WEBHOOK_TOKEN"))
    except alerts.AlertError as e:
        typer.echo(f"  score alert not sent: {e}. `signal-scorer notify` tries again.")
        return False
    if sent:
        typer.echo(f"  score alert sent: {len(sent)} change(s)")
    return True


def _guard(domain: str, include_test_set: bool) -> None:
    if not visible(domain, include_test_set):
        typer.echo(f"{domain} is in the held-out test set; its output stays hidden until labeling is done "
                   "(then pass --include-test-set).")
        raise typer.Exit(1)


@app.command()
def run(
    input: Path = typer.Option(ROOT / "data" / "sample_accounts.csv", "--input", "-i", help="CSV with a domain column"),
    limit: int = typer.Option(0, help="Only process the first N accounts (0 = all)"),
    refresh: bool = typer.Option(False, help="Ignore the HTTP cache (and stored LLM answers) and refetch"),
    max_spend: float = MAX_SPEND,
    stages: str = typer.Option("", help="Comma-separated stages to run, e.g. homepage,hiring (default: all)"),
):
    """Run every stage (or just --stages) for every account in the CSV."""
    settings, conn = _open(max_spend)
    names = [s.strip() for s in stages.split(",") if s.strip()]
    unknown = set(names) - {s.name for s in pipeline.STAGES}
    if unknown:
        typer.echo(f"Unknown stage(s) {sorted(unknown)}; choose from {[s.name for s in pipeline.STAGES]}")
        raise typer.Exit(1)
    selected = [s for s in pipeline.STAGES if s.name in names] if names else pipeline.STAGES
    accounts, rejects = ingest.read_accounts(input)
    for line_no, raw, reason in rejects:
        typer.echo(f"  rejected line {line_no}: {raw!r} ({reason})")
    if limit:
        accounts = accounts[:limit]
    db.upsert_accounts(conn, accounts)
    typer.echo(f"Running {len(accounts)} accounts ({len(rejects)} rejected rows), "
               f"spend cap ${settings.max_spend_usd:.2f}...")
    _remember_scores(conn)
    run_id = asyncio.run(pipeline.run_pipeline(conn, settings, accounts, stages=selected, refresh=refresh))
    _print_run(conn, run_id, include_test_set=False)
    _send_alerts(conn)


@app.command("retry-failed")
def retry_failed(max_spend: float = MAX_SPEND):
    """Rerun every account/stage whose last outcome was failed or skipped.

    Bypasses the HTTP cache: a cached 403 or timeout page would otherwise make the
    "retry" replay the same failure without ever asking the server again.
    """
    settings, conn = _open(max_spend)
    todo = pipeline.with_downstream(db.stages_to_retry(conn), ran=db.stages_ever_run(conn))
    if not todo:
        typer.echo("Nothing to retry: every stage's latest outcome is ok.")
        return
    accounts = db.load_accounts(conn, list(todo))
    typer.echo(f"Retrying {sum(len(s) for s in todo.values())} stage(s) across {len(accounts)} account(s), "
               f"spend cap ${settings.max_spend_usd:.2f}...")
    _remember_scores(conn)
    run_id = asyncio.run(pipeline.run_pipeline(conn, settings, accounts, only=todo, refresh=True))
    _print_run(conn, run_id, include_test_set=False)
    _send_alerts(conn)


@app.command()
def status(run_id: str = typer.Argument(None, help="Defaults to the latest run"),
           include_test_set: bool = INCLUDE_TEST):
    """Summarize a run: counts per stage and status, and every non-ok item with its error."""
    _, conn = _open()
    run_id = run_id or db.latest_run_id(conn)
    if not run_id:
        typer.echo("No runs yet.")
        return
    _print_run(conn, run_id, include_test_set)


@app.command()
def scores(include_test_set: bool = INCLUDE_TEST):
    """Ranked table of scored accounts; also writes out/scored_accounts.csv."""
    _, conn = _open()
    rows = []
    for (domain,) in conn.execute("SELECT domain FROM results WHERE stage = 'score'"):
        if not visible(domain, include_test_set):
            continue
        s = db.get_result(conn, domain, "score")
        rows.append({"domain": domain, "score": s["score"], "tier": s["tier"],
                     "provisional": s["provisional"], "unknown": ", ".join(s["unknown"]),
                     "reasons": " | ".join(s["reasons"])})
    rows.sort(key=lambda r: (review.TIER_ORDER[r["tier"]], -r["score"], r["domain"]))
    for r in rows:
        flag = " (provisional)" if r["provisional"] else ""
        typer.echo(f"  {r['tier']:<3}{r['score']:>4}  {r['domain']:<20}{flag}")
        for reason in r["reasons"].split(" | "):
            typer.echo(f"         {reason}")
    out = ROOT / "out" / "scored_accounts.csv"
    out.parent.mkdir(exist_ok=True)
    with out.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]) if rows else ["domain"])
        writer.writeheader()
        writer.writerows(rows)
    typer.echo(f"\nWrote {out}")


review_app = typer.Typer(no_args_is_help=True, help="Review low-confidence fields.")
app.add_typer(review_app, name="review")


@review_app.command("list")
def review_list(include_test_set: bool = INCLUDE_TEST):
    """Show the review queue (fields below review_threshold) and write out/review_queue.csv."""
    settings, conn = _open()
    rows = [r for r in review.build_queue(conn, settings.review_threshold) if visible(r["domain"], include_test_set)]
    for r in rows:
        typer.echo(f"  [{r['tier'] or '-'} {r['score'] if r['score'] is not None else '-':>3}] "
                   f"{r['domain']:<18} {r['field']:<15} {str(r['value'] or '-')[:28]:<28} {r['why']}")
    out = ROOT / "out" / "review_queue.csv"
    review.write_queue(rows, out)
    typer.echo(f"\n{len(rows)} item(s); wrote {out}")


def _apply_review(conn, settings, domain: str) -> None:
    """Re-enrich and re-score one account so a decision shows up immediately. No LLM call."""
    _remember_scores(conn)
    accounts = db.load_accounts(conn, [domain])
    run_id = asyncio.run(pipeline.run_pipeline(conn, settings, accounts, llm=None,
                                               only={domain: {"enrich", "score"}}))
    s = db.get_result(conn, domain, "score")
    typer.echo(f"  {domain}: now {s['tier']} {s['score']} (run {run_id})")
    _send_alerts(conn)


@review_app.command("approve")
def review_approve(domain: str, field: str, note: str = typer.Option("approved", help="Why"),
                   include_test_set: bool = INCLUDE_TEST):
    """Confirm the current value is right. It's locked in and leaves the queue."""
    settings, conn = _open()
    domain = ingest.normalize_domain(domain) or domain
    _guard(domain, include_test_set)
    value = review.current_value(conn, domain, field)
    if value is None:
        typer.echo(f"{domain} {field} has no value to approve; use `review correct` to set one.")
        raise typer.Exit(1)
    review.save_override(conn, domain, field, value, note)
    typer.echo(f"Approved {domain} {field} = {value!r}")
    _apply_review(conn, settings, domain)


@review_app.command("correct")
def review_correct(domain: str, field: str, value: str,
                   note: str = typer.Option("", help="Where you checked, e.g. 'LinkedIn: 201-500'"),
                   include_test_set: bool = INCLUDE_TEST):
    """Replace a value. Corrections override the model on every later run."""
    settings, conn = _open()
    domain = ingest.normalize_domain(domain) or domain
    _guard(domain, include_test_set)
    try:
        review.check_value(field, value)
        before = review.current_value(conn, domain, field)
    except ValueError as e:
        typer.echo(f"Not saved: {e}")
        raise typer.Exit(1)
    review.save_override(conn, domain, field, value, note or "corrected by reviewer")
    typer.echo(f"Corrected {domain} {field}: {before!r} -> {value!r}")
    _apply_review(conn, settings, domain)


def _hubspot_client(required: bool):
    token = secret("HUBSPOT_TOKEN")
    if not token and required:
        typer.echo("No HUBSPOT_TOKEN in .env. Use --dry-run to preview without one.")
        raise typer.Exit(1)
    return hubspot.HubSpot(token) if token else None


@app.command()
def sync(dry_run: bool = typer.Option(False, "--dry-run", help="Show what would be written; write nothing"),
         min_tier: str = typer.Option("DQ", help="Sync accounts at this tier or better (A, B, C, DQ=all)")):
    """Upsert scored accounts into HubSpot Companies, matched on ss_domain_key.
    Held-out test accounts are never synced."""
    settings, conn = _open()
    if min_tier not in hubspot.TIER_RANK:
        typer.echo(f"--min-tier must be one of {', '.join(hubspot.TIER_RANK)}")
        raise typer.Exit(1)
    client = _hubspot_client(required=not dry_run)
    try:
        report = hubspot.sync(conn, client, dry_run, min_tier, ROOT / "out", threshold=settings.review_threshold)
    except hubspot.SyncError as e:
        typer.echo(f"Sync stopped: {e}")
        raise typer.Exit(1)
    typer.echo(f"{'DRY RUN: nothing written. ' if dry_run else ''}{report['accounts']} account(s) at tier "
               f"{min_tier} or better (held-out test accounts excluded)")
    for name, action in report["schema"].items():
        typer.echo(f"  property {name:<18} {action}")
    if report["adoption"]:
        counts = {}
        for p in report["adoption"].values():
            counts[p["action"]] = counts.get(p["action"], 0) + 1
        typer.echo(f"  existing-record check: {counts}")
        verb = "would " if dry_run else ""
        for d, p in sorted(report["adoption"].items()):
            if p["action"] == "adopt":
                typer.echo(f"    {verb}adopt   {d:<20} HubSpot record {p['ids'][0]} (has this domain, no ss_domain_key)")
            elif p["action"] == "ambiguous":
                typer.echo(f"    {verb}skip    {d:<20} {len(p['ids'])} records share this domain: {p['ids']} -> review queue")
        if report["kept_builtin"]:
            typer.echo(f"  built-in fields left as the CRM has them (already filled): "
                       f"{len(report['kept_builtin'])} record(s)")
        for d, conflicts in sorted(report["conflicts"].items()):
            for c in conflicts:
                typer.echo(f"    CONFLICT {d:<20} {c['field']}: ours {_one_line(c['ours'])} | "
                           f"CRM {_one_line(c['crm'])} | {c['note']}")
    elif client is None:
        typer.echo("  existing-record check: skipped (no token, so the CRM wasn't read)")
    if not dry_run:
        typer.echo(f"  companies created: {report['created']}, updated: {report['updated']} "
                   f"(of which adopted: {report['adopted']}), skipped as ambiguous: {len(report['ambiguous'])}, "
                   f"held (downgrade on missing data): {len(report['held'])}, "
                   f"failed: {len(report['failed'])}")
        for f in report["failed"]:
            typer.echo(f"    failed: {f}")
    typer.echo(f"  payload: {ROOT / 'out' / 'hubspot_payload.json'}")


def _one_line(value) -> str:
    return " ".join(str(value or "(no value)").split())[:40]


@app.command()
def trace(domain: str, include_test_set: bool = INCLUDE_TEST):
    """Follow one account from raw domain to HubSpot record: sources, unsure fields,
    score, and exactly what was written or left alone."""
    settings, conn = _open()
    domain = ingest.normalize_domain(domain) or domain
    _guard(domain, include_test_set)
    for line in trace_lines(conn, domain, settings.review_threshold):
        typer.echo(line)


@app.command()
def notify(dry_run: bool = typer.Option(False, "--dry-run", help="Show the changes; send nothing")):
    """Send score changes to ALERT_WEBHOOK_URL (e.g. the n8n workflow in n8n/). `run`,
    `retry-failed` and `review` already do this; use it to retry a failed alert."""
    _, conn = _open()
    changes = alerts.find_changes(conn)
    for c in changes:
        typer.echo(f"  {c['domain']:<20} {c['old_tier']} {c['old_score']} -> {c['new_tier']} {c['new_score']}"
                   f"{' (provisional)' if c['provisional'] else ''}")
    typer.echo(f"{len(changes)} score change(s) not reported yet")
    if dry_run:
        return
    if not secret("ALERT_WEBHOOK_URL"):
        typer.echo("No ALERT_WEBHOOK_URL in .env, so there is nowhere to send them.")
        raise typer.Exit(1)
    if not _send_alerts(conn):
        raise typer.Exit(1)


@app.command("hubspot-check")
def hubspot_check():
    """Count HubSpot companies that share an ss_domain_key or domain (should be none)."""
    client = _hubspot_client(required=True)
    dupes = hubspot.find_duplicates(client)
    typer.echo(f"Companies with a domain: {dupes['companies_with_domain']}")
    typer.echo(f"Duplicates by ss_domain_key: {dupes['by_ss_domain_key'] or 'none'}")
    typer.echo(f"Duplicates by domain: {dupes['by_domain'] or 'none'}")


@app.command()
def show(domain: str, include_test_set: bool = INCLUDE_TEST):
    """Print one account's enriched record: each field, its value, source and evidence."""
    _, conn = _open()
    domain = ingest.normalize_domain(domain) or domain
    _guard(domain, include_test_set)
    record = db.get_result(conn, domain, "enrich")
    if not record:
        typer.echo(f"No enriched record for {domain}. Run `signal-scorer run` first.")
        raise typer.Exit(1)
    typer.echo(f"{record['domain']}  ({record['company_name'] or 'no name given'})")
    for name, f in record["fields"].items():
        typer.echo(f"\n  {name}: {f['value']!r}   [source: {f['source']}, confidence {f['confidence']:.2f}]")
        if f["evidence"]:
            typer.echo(f"      evidence: \"{f['evidence'][:160]}\"")
        typer.echo(f"      tried: {' -> '.join(f['tried'])}")
    typer.echo("\n  signals: " + json.dumps(record["signals"], indent=2).replace("\n", "\n  "))


@app.command("llm-report")
def llm_report(include_test_set: bool = INCLUDE_TEST):
    """What the research step returned: per-field outcomes, nulls by reason, cost."""
    _, conn = _open()
    rows = [json.loads(r["data"]) for r in conn.execute("SELECT domain, data FROM results WHERE stage = 'research'")
            if visible(r["domain"], include_test_set)]
    if not rows:
        typer.echo("No research results yet.")
        return
    outcomes = ("ok", "abstained", "missing_evidence", "evidence_not_found", "invalid_value")
    typer.echo(f"Accounts researched: {len(rows)}   models: {sorted({r['model'] for r in rows})}")
    typer.echo(f"\n  {'field':<16}" + "".join(f"{o:>20}" for o in outcomes))
    for field in ("industry", "employee_band", "business_model", "description"):
        counts = [sum(r["fields"][field]["outcome"] == o for r in rows) for o in outcomes]
        typer.echo(f"  {field:<16}" + "".join(f"{c:>20}" for c in counts))
    total = sum(r["cost_usd"] for r in rows)
    tokens_in = sum(r["usage"]["input_tokens"] for r in rows)
    tokens_out = sum(r["usage"]["output_tokens"] for r in rows)
    typer.echo(f"\n  Nulled by our evidence check: "
               f"{sum(r['fields'][f]['outcome'] == 'missing_evidence' for r in rows for f in r['fields'])} missing evidence, "
               f"{sum(r['fields'][f]['outcome'] == 'evidence_not_found' for r in rows for f in r['fields'])} quote not in source")
    typer.echo(f"  Homepage text truncated for {sum(r['homepage_text_truncated'] for r in rows)} account(s)")
    typer.echo(f"  Cost: ${total:.4f} total, ${total / len(rows):.4f} per account "
               f"(${100 * total / len(rows):.2f} per 100); tokens in {tokens_in:,}, out {tokens_out:,}")


@app.command()
def evaluate():
    """Compare machine output (before any review corrections) with data/labels/ground_truth.csv
    and write out/eval_report.md. Reports 'pending labels' until labels exist."""
    _, conn = _open()
    out = ROOT / "out" / "eval_report.md"
    try:
        summary = evaluation.run(conn, evaluation.LABELS, out, slice_path=ATS_SLICE)
    except ValueError as e:
        typer.echo(f"Labels file problem: {e}")
        raise typer.Exit(1)
    typer.echo(summary)
    typer.echo(f"Wrote {out}")


@app.command()
def label():
    """Open the blind labeling tool in your browser (Streamlit). Reads only the label CSVs
    and the rubric; never pipeline output."""
    import subprocess
    import sys
    app_file = ROOT / "app" / "label_app.py"
    raise typer.Exit(subprocess.call([sys.executable, "-m", "streamlit", "run", str(app_file)], cwd=ROOT))


def _print_run(conn, run_id: str, include_test_set: bool) -> None:
    """Run summary. Held-out test accounts are counted but not shown unless asked."""
    run = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    typer.echo(f"\nRun {run_id}: {run['status']}  (spent ${run['spent_usd'] or 0:.4f})")
    if run["stop_reason"]:
        typer.echo(f"  stop reason: {run['stop_reason']}")
    rows = conn.execute("SELECT domain, stage, status, error FROM run_log WHERE run_id = ? ORDER BY domain",
                        (run_id,)).fetchall()
    shown = [r for r in rows if visible(r["domain"], include_test_set)]
    hidden = {r["domain"] for r in rows} - {r["domain"] for r in shown}
    counts = {}
    for r in shown:
        counts[(r["stage"], r["status"])] = counts.get((r["stage"], r["status"]), 0) + 1
    for (stage, status_), n in sorted(counts.items()):
        typer.echo(f"  {stage:<12} {status_:<8} {n}")
    problems = [r for r in shown if r["status"] != "ok"]
    if problems:
        typer.echo("  Not ok:")
        for p in problems:
            typer.echo(f"    [{p['status']}] {p['domain']} / {p['stage']}: {p['error']}")
    if hidden:
        typer.echo(f"  ({len(hidden)} held-out test account(s) in this run: output hidden until labeling is done)")


if __name__ == "__main__":
    app()
