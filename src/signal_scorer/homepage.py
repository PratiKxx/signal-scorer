"""Stage: fetch the company homepage. Tech detection and LLM research both read it later."""
import html
import re

import httpx

from .errors import RetryableStatus, StageError

_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)


_META = re.compile(r"<meta\b[^>]*>", re.IGNORECASE)
_ATTR = re.compile(r"""(\w[\w:-]*)\s*=\s*(?:"([^"]*)"|'([^']*)')""")


def meta_description(markup: str) -> str | None:
    """<meta name="description"> or og:description: the company's own one-line pitch."""
    found = {}
    for tag in _META.findall(markup):
        attrs = {k.lower(): (a if a is not None else b) for k, a, b in _ATTR.findall(tag)}
        key = (attrs.get("name") or attrs.get("property") or "").lower()
        if key in ("description", "og:description") and attrs.get("content", "").strip():
            found.setdefault(key, " ".join(html.unescape(attrs["content"]).split()))
    return found.get("description") or found.get("og:description")


def page_title(markup: str) -> str | None:
    match = _TITLE.search(markup)
    if not match:
        return None
    return " ".join(html.unescape(match.group(1)).split()) or None


async def fetch_homepage(account, ctx) -> dict:
    """Try https://domain/ then https://www.domain/: some sites only answer on one.

    The raw HTML stays in the HTTP cache (keyed by `requested_url`); the result only keeps
    a summary, so later stages re-read the page from the cache without refetching it.
    """
    problems = []
    for url in (f"https://{account.domain}/", f"https://www.{account.domain}/"):
        try:
            r = await ctx.fetcher.get(url)
        except (httpx.HTTPError, RetryableStatus) as e:
            problems.append(f"{url}: {type(e).__name__}: {e}")
            continue
        if r.status < 400 and "html" in r.content_type:
            return {
                "requested_url": url,
                "final_url": r.final_url,
                "status": r.status,
                "title": page_title(r.text),
                "meta_description": meta_description(r.text),
                "html_chars": len(r.text),
                "from_cache": r.from_cache,
            }
        problems.append(f"{url}: HTTP {r.status} {r.content_type or 'no content-type'}")
    raise StageError("; ".join(problems))
