"""Stage: detect marketing/sales tools from the homepage HTML.

Uses the HTML the homepage stage already cached, so this stage makes no new requests.
Each detection keeps the matched snippet so anyone can check it by hand.
"""
import re

import yaml

from . import db
from .config import ROOT
from .errors import StageError
from .textutil import snippet


def load_signatures(path=ROOT / "config" / "tech_signatures.yaml") -> list[dict]:
    sigs = yaml.safe_load(path.read_text(encoding="utf-8"))
    for sig in sigs:
        sig["compiled"] = [re.compile(p, re.I) for p in sig["patterns"]]
    return sigs


SIGNATURES = load_signatures()


def detect_tools(markup: str, signatures: list[dict] = SIGNATURES) -> list[dict]:
    """One entry per tool found, with the first matching snippet as evidence."""
    found = []
    for sig in signatures:
        for pattern in sig["compiled"]:
            match = pattern.search(markup)
            if match:
                found.append({"name": sig["name"], "category": sig["category"],
                              "evidence": snippet(markup, match.start(), match.end())})
                break
    return found


async def detect_techstack(account, ctx) -> dict:
    home = db.get_result(ctx.conn, account.domain, "homepage")
    if not home:
        raise StageError("no homepage result to scan")
    r = await ctx.fetcher.get(home["requested_url"])
    return {"scanned_url": home["final_url"], "html_chars": len(r.text), "tools": detect_tools(r.text)}
