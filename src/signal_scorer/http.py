"""The only way the pipeline touches the network.

Putting caching, robots.txt, rate limiting and retries in one place means no stage can
forget to be polite, and tests can swap the network for recorded responses by passing an
httpx.MockTransport.
"""
import asyncio
import sqlite3
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx
from protego import Protego
from tenacity import AsyncRetrying, retry_if_exception_type, stop_after_attempt, wait_exponential

from . import db
from .config import HttpSettings
from .errors import RetryableStatus, RobotsDisallowed

TEXT_TYPES = ("text/", "json", "xml", "javascript")


@dataclass
class FetchResult:
    url: str          # what we asked for (also the cache key)
    final_url: str    # where redirects ended up
    status: int
    content_type: str
    text: str
    from_cache: bool


class Fetcher:
    def __init__(self, conn: sqlite3.Connection, settings: HttpSettings,
                 refresh: bool = False, transport: httpx.AsyncBaseTransport | None = None):
        self.conn = conn
        self.s = settings
        self.refresh = refresh
        self.client = httpx.AsyncClient(
            headers={"User-Agent": settings.user_agent},
            timeout=settings.timeout_seconds,
            follow_redirects=True,
            transport=transport,
        )
        self.in_flight = asyncio.Semaphore(settings.max_concurrency)
        self.host_locks: dict[str, asyncio.Lock] = {}
        self.host_last_request: dict[str, float] = {}
        self.robots: dict[str, Protego | bool] = {}  # True/False = allow/disallow everything
        self.crawl_delay: dict[str, float] = {}      # host -> seconds, from robots.txt
        self.network_requests = 0  # handy for tests and for "did the cache work?" checks

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.client.aclose()

    async def get(self, url: str, check_robots: bool = True) -> FetchResult:
        """Cached GET. 4xx answers are cached too: a 404 for a guessed job-board token is
        a real answer, and caching it stops reruns from asking again. 5xx is never cached."""
        if not self.refresh:
            row = db.cache_get(self.conn, url, self.s.cache_ttl_hours * 3600)
            if row:
                return FetchResult(url, row["final_url"], row["status"], row["content_type"],
                                   row["body"], from_cache=True)
        if check_robots and not await self.allowed(url):
            raise RobotsDisallowed(url)
        result = await self._get_with_retries(url)
        db.cache_put(self.conn, url, result.final_url, result.status, result.content_type, result.text)
        return result

    async def allowed(self, url: str) -> bool:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        if origin not in self.robots:
            self.robots[origin] = await self._load_robots(origin)
            rules = self.robots[origin]
            delay = None if isinstance(rules, bool) else rules.crawl_delay(self.s.robots_token)
            if delay:  # e.g. api.lever.co asks for 1s; never go faster than the site asks
                self.crawl_delay[parts.hostname or ""] = float(delay)
        rules = self.robots[origin]
        return rules if isinstance(rules, bool) else rules.can_fetch(url, self.s.robots_token)

    async def _load_robots(self, origin: str) -> "Protego | bool":
        """Follows RFC 9309: a 4xx robots.txt means no rules (allow all); a 5xx or an
        unreachable server means we must assume everything is disallowed. A 429 that
        survives our retries is treated like 5xx, as Google does.

        Parsing uses protego, not urllib.robotparser: the stdlib parser reads
        "Disallow: /?" as "Disallow: /" (it blocked all of fivetran.com in testing) and
        doesn't understand the * and $ wildcards that RFC 9309 defines.
        """
        try:
            r = await self.get(f"{origin}/robots.txt", check_robots=False)
        except (httpx.HTTPError, RetryableStatus):
            return False
        if 200 <= r.status < 300:
            return Protego.parse(r.text)
        return True

    async def _get_with_retries(self, url: str) -> FetchResult:
        """Retry only failures that might go away (network errors, 429, 5xx), with
        exponential backoff so a struggling server gets more breathing room each time."""
        async for attempt in AsyncRetrying(
            stop=stop_after_attempt(self.s.max_retries),
            wait=wait_exponential(multiplier=self.s.retry_backoff_seconds, max=30),
            retry=retry_if_exception_type((httpx.TransportError, RetryableStatus)),
            reraise=True,
        ):
            with attempt:
                return await self._get_once(url)

    async def _get_once(self, url: str) -> FetchResult:
        await self._wait_for_host(urlsplit(url).hostname or "")
        async with self.in_flight:
            self.network_requests += 1
            r = await self.client.get(url)
        if r.status_code == 429 or r.status_code >= 500:
            raise RetryableStatus(r.status_code, url)
        content_type = r.headers.get("content-type", "")
        is_text = any(t in content_type for t in TEXT_TYPES)
        text = r.text[: self.s.max_body_chars] if is_text else ""
        return FetchResult(url, str(r.url), r.status_code, content_type, text, from_cache=False)

    async def _wait_for_host(self, host: str) -> None:
        """Keep at least per_host_interval_seconds between requests to the same host, so
        8 concurrent workers never hammer one site. Other hosts aren't held up."""
        lock = self.host_locks.setdefault(host, asyncio.Lock())
        interval = max(self.s.per_host_interval_seconds, self.crawl_delay.get(host, 0.0))
        async with lock:
            gap = self.host_last_request.get(host, 0.0) + interval - time.monotonic()
            if gap > 0:
                await asyncio.sleep(gap)
            self.host_last_request[host] = time.monotonic()
