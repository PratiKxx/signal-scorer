"""Read the input CSV and turn messy domain strings into one canonical key per company."""
import csv
import re
from pathlib import Path
from urllib.parse import urlsplit

from .models import Account

_VALID_HOST = re.compile(r"^[a-z0-9-]+(\.[a-z0-9-]+)+$")


def normalize_domain(raw: str | None) -> str | None:
    """Make "https://www.Stripe.com/pricing" and "stripe.com" the same key.

    The normalized domain is the cache key, the dedupe key and later the HubSpot match key
    (ss_domain_key), so every variant of a company must collapse to one string. Returns None
    for values that aren't a usable domain so the caller can report them instead of crashing.
    Subdomains other than www are kept: without the public-suffix list we can't tell
    "app.foo.com" (strip) from "foo.co.uk" (keep), and guessing wrong would merge companies.
    """
    if not raw:
        return None
    text = raw.strip().lower()
    if "@" in text and "://" not in text:  # an email address: keep the part after @
        text = text.rsplit("@", 1)[1]
    if "://" not in text:
        text = "//" + text  # tells urlsplit that what follows is a host, not a path
    try:
        host = urlsplit(text).hostname  # drops scheme, port, path, query, user:pass@
    except ValueError:
        return None
    if not host:
        return None
    host = host.rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    return host if _VALID_HOST.match(host) else None


def read_accounts(path: Path) -> tuple[list[Account], list[tuple[int, str, str]]]:
    """Return (accounts, rejects). Rejects are (line_number, raw_value, reason).

    Bad rows are reported, not silently dropped, so you know the input had problems.
    The first occurrence of a domain wins; later duplicates are reported as rejects.
    """
    accounts: list[Account] = []
    rejects: list[tuple[int, str, str]] = []
    seen: set[str] = set()
    with path.open(newline="", encoding="utf-8-sig") as f:  # -sig: tolerate Excel's BOM
        reader = csv.DictReader(f)
        columns = {name.strip().lower(): name for name in (reader.fieldnames or [])}
        if "domain" not in columns:
            raise ValueError(f"{path} needs a 'domain' column; found {reader.fieldnames}")
        name_col = columns.get("company_name") or columns.get("name")
        for line_no, row in enumerate(reader, start=2):  # line 1 is the header
            raw = row.get(columns["domain"]) or ""
            domain = normalize_domain(raw)
            if domain is None:
                rejects.append((line_no, raw, "not a valid domain"))
                continue
            if domain in seen:
                rejects.append((line_no, raw, f"duplicate of {domain}"))
                continue
            seen.add(domain)
            name = (row.get(name_col) or "").strip() if name_col else ""
            accounts.append(Account(domain=domain, company_name=name or None))
    return accounts, rejects
