"""SQLite storage: HTTP cache, run log, per-stage results, human overrides.

One local file, no server: anyone can open it with `sqlite3` and see exactly what
happened. Autocommit mode means every log row is on disk the moment it's written, so a
crash or Ctrl+C never loses the record of what already ran.
"""
import json
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

from .models import Account

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    domain TEXT PRIMARY KEY,
    company_name TEXT,
    added_at TEXT
);
CREATE TABLE IF NOT EXISTS http_cache (
    url TEXT PRIMARY KEY,
    final_url TEXT,
    status INTEGER,
    content_type TEXT,
    body TEXT,
    fetched_at REAL
);
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    started_at TEXT,
    finished_at TEXT,
    status TEXT,
    stop_reason TEXT,
    spent_usd REAL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS run_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT,
    domain TEXT,
    stage TEXT,
    status TEXT CHECK (status IN ('ok', 'failed', 'skipped')),
    error TEXT,
    duration_ms INTEGER,
    logged_at TEXT
);
CREATE INDEX IF NOT EXISTS run_log_by_item ON run_log (domain, stage, id);
CREATE TABLE IF NOT EXISTS results (
    domain TEXT,
    stage TEXT,
    data TEXT,
    updated_at TEXT,
    PRIMARY KEY (domain, stage)
);
CREATE TABLE IF NOT EXISTS review_items (
    domain TEXT,
    kind TEXT,
    detail TEXT,
    created_at TEXT,
    PRIMARY KEY (domain, kind)
);
CREATE TABLE IF NOT EXISTS crm_writes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    domain TEXT,
    hubspot_id TEXT,
    action TEXT,
    changes TEXT,
    kept TEXT,
    synced_at TEXT
);
CREATE TABLE IF NOT EXISTS alerted_scores (
    domain TEXT PRIMARY KEY,
    score INTEGER,
    tier TEXT,
    reasons TEXT,
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS overrides (
    domain TEXT,
    field TEXT,
    value TEXT,
    note TEXT,
    created_at TEXT,
    PRIMARY KEY (domain, field)
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(path: Path | str) -> sqlite3.Connection:
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None)  # autocommit, see module docstring
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


# --- accounts -------------------------------------------------------------------------

def upsert_accounts(conn: sqlite3.Connection, accounts: list[Account]) -> None:
    """Remember the accounts so `retry-failed` can run without the original CSV."""
    conn.executemany(
        "INSERT INTO accounts (domain, company_name, added_at) VALUES (?, ?, ?) "
        "ON CONFLICT(domain) DO UPDATE SET company_name = COALESCE(excluded.company_name, company_name)",
        [(a.domain, a.company_name, now_iso()) for a in accounts],
    )


def load_accounts(conn: sqlite3.Connection, domains: list[str]) -> list[Account]:
    marks = ",".join("?" * len(domains))
    rows = conn.execute(f"SELECT domain, company_name FROM accounts WHERE domain IN ({marks})", domains)
    return [Account(domain=r["domain"], company_name=r["company_name"]) for r in rows]


# --- http cache -----------------------------------------------------------------------

def cache_get(conn: sqlite3.Connection, url: str, max_age_seconds: float) -> sqlite3.Row | None:
    row = conn.execute("SELECT * FROM http_cache WHERE url = ?", (url,)).fetchone()
    if row and time.time() - row["fetched_at"] < max_age_seconds:
        return row
    return None


def cache_put(conn, url, final_url, status, content_type, body) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO http_cache (url, final_url, status, content_type, body, fetched_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (url, final_url, status, content_type, body, time.time()),
    )


# --- runs and the run log -------------------------------------------------------------

def start_run(conn: sqlite3.Connection, run_id: str) -> None:
    conn.execute("INSERT INTO runs (run_id, started_at, status) VALUES (?, ?, 'running')", (run_id, now_iso()))


def finish_run(conn, run_id: str, status: str, stop_reason: str | None, spent_usd: float) -> None:
    conn.execute(
        "UPDATE runs SET finished_at = ?, status = ?, stop_reason = ?, spent_usd = ? WHERE run_id = ?",
        (now_iso(), status, stop_reason, spent_usd, run_id),
    )


def log_stage(conn, run_id, domain, stage, status, error, duration_ms) -> None:
    conn.execute(
        "INSERT INTO run_log (run_id, domain, stage, status, error, duration_ms, logged_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (run_id, domain, stage, status, error, duration_ms, now_iso()),
    )


def latest_status(conn, domain: str, stage: str) -> str | None:
    """The most recent outcome of this stage for this account, across all runs."""
    row = conn.execute(
        "SELECT status FROM run_log WHERE domain = ? AND stage = ? ORDER BY id DESC LIMIT 1",
        (domain, stage),
    ).fetchone()
    return row["status"] if row else None


def latest_log(conn, domain: str, stage: str) -> sqlite3.Row | None:
    """Status plus the error, for telling a person why a source gave us nothing."""
    return conn.execute("SELECT status, error, logged_at FROM run_log WHERE domain = ? AND stage = ? "
                        "ORDER BY id DESC LIMIT 1", (domain, stage)).fetchone()


def stages_to_retry(conn) -> dict[str, set[str]]:
    """Every (account, stage) whose most recent outcome wasn't ok, grouped by account."""
    rows = conn.execute(
        """
        SELECT domain, stage FROM run_log AS r
        WHERE id = (SELECT MAX(id) FROM run_log WHERE domain = r.domain AND stage = r.stage)
          AND status != 'ok'
        """
    )
    todo: dict[str, set[str]] = {}
    for r in rows:
        todo.setdefault(r["domain"], set()).add(r["stage"])
    return todo


def stages_ever_run(conn) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for r in conn.execute("SELECT DISTINCT domain, stage FROM run_log"):
        out.setdefault(r["domain"], set()).add(r["stage"])
    return out


def latest_run_id(conn) -> str | None:
    row = conn.execute("SELECT run_id FROM runs ORDER BY started_at DESC, rowid DESC LIMIT 1").fetchone()
    return row["run_id"] if row else None


# --- stage results --------------------------------------------------------------------

def save_result(conn, domain: str, stage: str, data: dict) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO results (domain, stage, data, updated_at) VALUES (?, ?, ?, ?)",
        (domain, stage, json.dumps(data), now_iso()),
    )


def set_review_item(conn, domain: str, kind: str, detail: dict) -> None:
    """Problems for a person that aren't a field value, e.g. an ambiguous CRM match."""
    conn.execute("INSERT OR REPLACE INTO review_items (domain, kind, detail, created_at) VALUES (?, ?, ?, ?)",
                 (domain, kind, json.dumps(detail), now_iso()))


def clear_review_item(conn, domain: str, kind: str) -> None:
    conn.execute("DELETE FROM review_items WHERE domain = ? AND kind = ?", (domain, kind))


def get_review_items(conn) -> list[dict]:
    rows = conn.execute("SELECT domain, kind, detail FROM review_items ORDER BY domain")
    return [{"domain": r["domain"], "kind": r["kind"], "detail": json.loads(r["detail"])} for r in rows]


def log_crm_write(conn, domain: str, hubspot_id: str, action: str, changes: dict, kept: list[str]) -> None:
    """Before and after of every CRM write, so a wrong value can be traced and put back."""
    conn.execute("INSERT INTO crm_writes (domain, hubspot_id, action, changes, kept, synced_at) "
                 "VALUES (?, ?, ?, ?, ?, ?)",
                 (domain, hubspot_id, action, json.dumps(changes), json.dumps(kept), now_iso()))


def latest_crm_write(conn, domain: str) -> dict | None:
    row = conn.execute("SELECT * FROM crm_writes WHERE domain = ? ORDER BY id DESC LIMIT 1", (domain,)).fetchone()
    return {**dict(row), "changes": json.loads(row["changes"]), "kept": json.loads(row["kept"])} if row else None


def result_updated_at(conn, domain: str, stage: str) -> str | None:
    row = conn.execute("SELECT updated_at FROM results WHERE domain = ? AND stage = ?", (domain, stage)).fetchone()
    return row["updated_at"] if row else None


def get_overrides(conn, domain: str) -> dict[str, dict]:
    rows = conn.execute("SELECT field, value, note FROM overrides WHERE domain = ?", (domain,))
    return {r["field"]: {"value": r["value"], "note": r["note"]} for r in rows}


def get_result(conn, domain: str, stage: str) -> dict | None:
    row = conn.execute("SELECT data FROM results WHERE domain = ? AND stage = ?", (domain, stage)).fetchone()
    return json.loads(row["data"]) if row else None
