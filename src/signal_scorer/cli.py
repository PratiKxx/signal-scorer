"""Command-line entry point. Commands only parse arguments and print; logic lives elsewhere."""
import asyncio
from pathlib import Path

import typer

from . import db, ingest, pipeline
from .config import ROOT, load_settings

app = typer.Typer(add_completion=False, no_args_is_help=True,
                  help="Signal-based account scoring and enrichment.")


def _open():
    settings = load_settings()
    return settings, db.connect(settings.db_file())


@app.command()
def run(
    input: Path = typer.Option(ROOT / "data" / "sample_accounts.csv", "--input", "-i", help="CSV with a domain column"),
    limit: int = typer.Option(0, help="Only process the first N accounts (0 = all)"),
    refresh: bool = typer.Option(False, help="Ignore the HTTP cache and refetch everything"),
):
    """Run every stage for every account in the CSV."""
    settings, conn = _open()
    accounts, rejects = ingest.read_accounts(input)
    for line_no, raw, reason in rejects:
        typer.echo(f"  rejected line {line_no}: {raw!r} ({reason})")
    if limit:
        accounts = accounts[:limit]
    db.upsert_accounts(conn, accounts)
    typer.echo(f"Running {len(accounts)} accounts ({len(rejects)} rejected rows)...")
    run_id = asyncio.run(pipeline.run_pipeline(conn, settings, accounts, refresh=refresh))
    _print_run(conn, run_id)


@app.command("retry-failed")
def retry_failed():
    """Rerun every account/stage whose last outcome was failed or skipped.

    Bypasses the HTTP cache: a cached 403 or timeout page would otherwise make the
    "retry" replay the same failure without ever asking the server again.
    """
    settings, conn = _open()
    todo = db.stages_to_retry(conn)
    if not todo:
        typer.echo("Nothing to retry: every stage's latest outcome is ok.")
        return
    accounts = db.load_accounts(conn, list(todo))
    typer.echo(f"Retrying {sum(len(s) for s in todo.values())} stage(s) across {len(accounts)} account(s)...")
    run_id = asyncio.run(pipeline.run_pipeline(conn, settings, accounts, only=todo, refresh=True))
    _print_run(conn, run_id)


@app.command()
def status(run_id: str = typer.Argument(None, help="Defaults to the latest run")):
    """Summarize a run: counts per stage and status, and every non-ok item with its error."""
    _, conn = _open()
    run_id = run_id or db.latest_run_id(conn)
    if not run_id:
        typer.echo("No runs yet.")
        return
    _print_run(conn, run_id)


def _print_run(conn, run_id: str) -> None:
    run = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    typer.echo(f"\nRun {run_id}: {run['status']}  (spent ${run['spent_usd'] or 0:.4f})")
    if run["stop_reason"]:
        typer.echo(f"  stop reason: {run['stop_reason']}")
    counts = conn.execute(
        "SELECT stage, status, COUNT(*) AS n FROM run_log WHERE run_id = ? GROUP BY stage, status ORDER BY stage, status",
        (run_id,),
    )
    for row in counts:
        typer.echo(f"  {row['stage']:<12} {row['status']:<8} {row['n']}")
    problems = conn.execute(
        "SELECT domain, stage, status, error FROM run_log WHERE run_id = ? AND status != 'ok' ORDER BY domain",
        (run_id,),
    ).fetchall()
    if problems:
        typer.echo("  Not ok:")
        for p in problems:
            typer.echo(f"    [{p['status']}] {p['domain']} / {p['stage']}: {p['error']}")


if __name__ == "__main__":
    app()
