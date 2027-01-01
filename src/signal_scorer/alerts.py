"""Score-change alerts: tell a webhook (an n8n workflow) when an account's score moves.

The database remembers the last score we reported for each account. An alert is due when
the current score or tier differs from that. The first time an account is seen, its score
is only remembered: a brand-new score isn't a change.

Delivery is at least once. The remembered score moves forward only after the webhook
answers 2xx, and the n8n workflow answers only after its email is sent, so a failed alert
goes out again with the next run. If the answer itself is lost, an alert can repeat.

Held-out test accounts are never sent, the same as in `sync`.
"""
import json
import sqlite3

import httpx

from . import db
from .heldout import visible


class AlertError(Exception):
    """The webhook didn't confirm the alert. Nothing is marked as sent."""


def _current(conn: sqlite3.Connection) -> dict[str, dict]:
    rows = conn.execute("SELECT domain, data FROM results WHERE stage = 'score' ORDER BY domain")
    return {r["domain"]: json.loads(r["data"]) for r in rows if visible(r["domain"])}


def _remember(conn: sqlite3.Connection, domain: str, s: dict) -> None:
    conn.execute("INSERT OR REPLACE INTO alerted_scores (domain, score, tier, reasons, updated_at) "
                 "VALUES (?, ?, ?, ?, ?)",
                 (domain, s["score"], s["tier"], json.dumps(s["reasons"]), db.now_iso()))


def remember_new(conn: sqlite3.Connection) -> int:
    """Remember accounts never seen here. Call it before a run too, so the run's own
    changes are compared with the scores from before it."""
    known = {r["domain"] for r in conn.execute("SELECT domain FROM alerted_scores")}
    new = {d: s for d, s in _current(conn).items() if d not in known}
    for domain, s in new.items():
        _remember(conn, domain, s)
    return len(new)


def find_changes(conn: sqlite3.Connection) -> list[dict]:
    """Accounts whose score or tier differs from the last one reported, biggest move first."""
    names = {r["domain"]: r["company_name"] for r in conn.execute("SELECT domain, company_name FROM accounts")}
    current, changes = _current(conn), []
    for old in conn.execute("SELECT * FROM alerted_scores ORDER BY domain"):
        s = current.get(old["domain"])
        if s is None or (s["score"], s["tier"]) == (old["score"], old["tier"]):
            continue
        before = json.loads(old["reasons"])
        changes.append({
            "domain": old["domain"], "company_name": names.get(old["domain"]),
            "old_score": old["score"], "new_score": s["score"],
            "old_tier": old["tier"], "new_tier": s["tier"],
            "provisional": s["provisional"],  # a source was missing, so a drop may not be real
            "reasons_added": [r for r in s["reasons"] if r not in before],
            "reasons_removed": [r for r in before if r not in s["reasons"]],
        })
    return sorted(changes, key=lambda c: (-abs(c["new_score"] - c["old_score"]), c["domain"]))


def send(conn: sqlite3.Connection, url: str, token: str | None = None,
         transport: httpx.BaseTransport | None = None) -> list[dict]:
    """Post every change as one request and return them. Raises AlertError if it isn't confirmed."""
    remember_new(conn)
    changes = find_changes(conn)
    if not changes:
        return []
    headers = {"X-Signal-Scorer-Token": token} if token else {}
    try:
        with httpx.Client(timeout=30, transport=transport) as client:
            r = client.post(url, headers=headers,
                            json={"event": "score_changes", "sent_at": db.now_iso(), "changes": changes})
    except (httpx.HTTPError, httpx.InvalidURL) as e:
        raise AlertError(f"could not reach the webhook ({type(e).__name__})") from e
    if not r.is_success:
        raise AlertError(f"the webhook answered {r.status_code}")
    current = _current(conn)
    for c in changes:
        _remember(conn, c["domain"], current[c["domain"]])
    return changes
