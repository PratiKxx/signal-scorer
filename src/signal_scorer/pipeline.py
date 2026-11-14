"""Runs each account through the stages and records every outcome in the run log."""
import asyncio
import secrets
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Awaitable, Callable

import httpx

from . import db
from .budget import Budget
from .config import Settings
from .errors import StageSkipped
from .hiring import fetch_hiring
from .homepage import fetch_homepage
from .techstack import detect_techstack
from .http import Fetcher
from .models import Account


@dataclass
class Context:
    """Everything a stage may need, passed explicitly instead of via globals."""
    conn: sqlite3.Connection
    fetcher: Fetcher
    budget: Budget
    run_id: str


@dataclass
class Stage:
    name: str
    fn: Callable[[Account, Context], Awaitable[dict]]
    depends_on: tuple[str, ...] = ()


# Order matters: a stage runs after the ones it depends on. Hiring doesn't depend on the
# homepage (job-board APIs work without it) but uses it for the careers-page scan if present.
# Later phases append: research, enrich, score.
STAGES = [
    Stage("homepage", fetch_homepage),
    Stage("hiring", fetch_hiring),
    Stage("techstack", detect_techstack, depends_on=("homepage",)),
]


async def run_stage(ctx: Context, account: Account, stage: Stage) -> None:
    """Run one stage and log ok/failed/skipped. Never raises: one account's broken
    website must not take down a 500-account run."""
    started = time.monotonic()
    error = None
    blocked = [d for d in stage.depends_on if db.latest_status(ctx.conn, account.domain, d) != "ok"]
    if ctx.budget.stopped:
        status, error = "skipped", ctx.budget.stop_reason()
    elif blocked:
        status, error = "skipped", f"needs {', '.join(blocked)}, which is not ok"
    else:
        try:
            data = await stage.fn(account, ctx)
            db.save_result(ctx.conn, account.domain, stage.name, data)
            status = "ok"
        except StageSkipped as e:
            status, error = "skipped", str(e)
        except Exception as e:  # noqa: BLE001 - deliberate: record any failure, keep going
            status, error = "failed", f"{type(e).__name__}: {e}"
    duration_ms = int((time.monotonic() - started) * 1000)
    db.log_stage(ctx.conn, ctx.run_id, account.domain, stage.name, status, error, duration_ms)


async def run_account(ctx: Context, account: Account, stages: list[Stage], only: set[str] | None) -> None:
    for stage in stages:
        if only is None or stage.name in only:
            await run_stage(ctx, account, stage)


async def run_pipeline(
    conn: sqlite3.Connection,
    settings: Settings,
    accounts: list[Account],
    stages: list[Stage] = STAGES,
    only: dict[str, set[str]] | None = None,
    refresh: bool = False,
    transport: httpx.AsyncBaseTransport | None = None,
) -> str:
    """Process all accounts concurrently and return the run id.

    `only` maps domain -> stage names to run (used by retry-failed); None means all stages.
    The runs row is always closed, even on Ctrl+C, so `status` never shows a ghost run.
    """
    run_id = datetime.now().strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(2)
    db.start_run(conn, run_id)
    budget = Budget(settings.max_spend_usd)
    run_status, stop_reason = "interrupted", "run did not finish (crash or Ctrl+C)"
    try:
        async with Fetcher(conn, settings.http, refresh=refresh, transport=transport) as fetcher:
            ctx = Context(conn, fetcher, budget, run_id)
            await asyncio.gather(*(
                run_account(ctx, a, stages, None if only is None else only.get(a.domain, set()))
                for a in accounts
            ))
        if budget.stopped:
            run_status, stop_reason = "stopped_budget", budget.stop_reason()
        else:
            run_status, stop_reason = "completed", None
    finally:
        db.finish_run(conn, run_id, run_status, stop_reason, budget.spent)
    return run_id
