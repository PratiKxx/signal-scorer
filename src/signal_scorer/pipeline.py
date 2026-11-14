"""Runs each account through the stages and records every outcome in the run log."""
import asyncio
import secrets
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Awaitable, Callable

import anthropic
import httpx

from . import db
from .budget import Budget
from .config import Settings, secret
from .enrich import enrich_account
from .errors import StageSkipped
from .hiring import fetch_hiring
from .homepage import fetch_homepage
from .http import Fetcher
from .models import Account
from .research import research_company
from .scoring import score_account
from .techstack import detect_techstack


@dataclass
class Context:
    """Everything a stage may need, passed explicitly instead of via globals."""
    conn: sqlite3.Connection
    fetcher: Fetcher
    budget: Budget
    run_id: str
    settings: Settings
    llm: Any = None  # anthropic.AsyncAnthropic, or None when there's no API key
    llm_slots: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(4))


@dataclass
class Stage:
    name: str
    fn: Callable[[Account, Context], Awaitable[dict]]
    depends_on: tuple[str, ...] = ()


# Order matters: a stage runs after the ones it depends on. Hiring doesn't depend on the
# homepage (job-board APIs work without it) but uses it for the careers-page scan if present.
# Enrich depends on nothing: it uses whatever sources succeeded and says which ones didn't.
STAGES = [
    Stage("homepage", fetch_homepage),
    Stage("hiring", fetch_hiring),
    Stage("techstack", detect_techstack, depends_on=("homepage",)),
    Stage("research", research_company, depends_on=("homepage",)),
    Stage("enrich", enrich_account),
    Stage("score", score_account, depends_on=("enrich",)),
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


def with_downstream(todo: dict[str, set[str]], stages: list[Stage] = STAGES,
                    ran: dict[str, set[str]] | None = None) -> dict[str, set[str]]:
    """Rerunning a stage also reruns the stages after it. Otherwise a retried research
    stage would succeed while `enrich` kept its old result built without research.
    With `ran` (domain -> stages that have ever run), only stages that already ran are
    added, so an account run with --stages homepage,hiring never picks up paid research."""
    order = [s.name for s in stages]
    out = {}
    for domain, names in todo.items():
        positions = [order.index(n) for n in names if n in order]
        if positions:
            downstream = set(order[min(positions):])
            if ran is not None:
                downstream = {n for n in downstream if n in names or n in ran.get(domain, set())}
            out[domain] = downstream
    return out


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
    llm: Any = "from_env",
) -> str:
    """Process all accounts concurrently and return the run id.

    `only` maps domain -> stage names to run (used by retry-failed); None means all stages.
    `llm` is an Anthropic client; by default one is made from ANTHROPIC_API_KEY in .env
    (None if there's no key, and the research stage is then skipped). Tests pass a fake.
    The runs row is always closed, even on Ctrl+C, so `status` never shows a ghost run.
    """
    if llm == "from_env":
        key = secret("ANTHROPIC_API_KEY")
        llm = anthropic.AsyncAnthropic(api_key=key) if key else None
    run_id = datetime.now().strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(2)
    db.start_run(conn, run_id)
    budget = Budget(settings.max_spend_usd)
    run_status, stop_reason = "interrupted", "run did not finish (crash or Ctrl+C)"
    try:
        async with Fetcher(conn, settings.http, refresh=refresh, transport=transport) as fetcher:
            ctx = Context(conn, fetcher, budget, run_id, settings, llm,
                          asyncio.Semaphore(settings.llm.max_concurrency))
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
