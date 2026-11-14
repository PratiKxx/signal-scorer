"""Fetcher behaviour against a fake network (httpx.MockTransport). No real requests."""
import asyncio
import time
from pathlib import Path

import httpx
import pytest

from signal_scorer.errors import RetryableStatus, RobotsDisallowed
from signal_scorer.http import Fetcher


def make_transport(routes: dict, calls: list):
    """routes maps URL -> list of (status, body, content_type); each call pops the next one
    (the last one repeats). Every request is appended to `calls` so tests can count them."""
    def handler(request: httpx.Request):
        url = str(request.url)
        calls.append((url, request.headers.get("user-agent")))
        if url not in routes:
            return httpx.Response(404, text="not found", headers={"content-type": "text/plain"})
        queue = routes[url]
        status, body, ctype = queue.pop(0) if len(queue) > 1 else queue[0]
        return httpx.Response(status, text=body, headers={"content-type": ctype})
    return httpx.MockTransport(handler)


HTML = "text/html; charset=utf-8"
ROOT_FIXTURES = Path(__file__).parent / "fixtures"


def fetch(conn, settings, routes, url, calls=None, **kw):
    calls = [] if calls is None else calls

    async def go():
        async with Fetcher(conn, settings.http, transport=make_transport(routes, calls), **kw) as f:
            return await f.get(url)
    return asyncio.run(go()), calls


def test_second_fetch_comes_from_cache(conn, settings):
    routes = {"https://a.com/": [(200, "<title>A</title>", HTML)]}
    first, calls = fetch(conn, settings, routes, "https://a.com/")
    second, calls2 = fetch(conn, settings, routes, "https://a.com/")
    assert first.from_cache is False and second.from_cache is True
    assert calls2 == []  # no network at all the second time (robots.txt was cached too)
    assert second.text == "<title>A</title>"


def test_refresh_bypasses_cache(conn, settings):
    routes = {"https://a.com/": [(200, "x", HTML)]}
    fetch(conn, settings, routes, "https://a.com/")
    result, calls = fetch(conn, settings, routes, "https://a.com/", refresh=True)
    assert result.from_cache is False
    assert "https://a.com/" in [u for u, _ in calls]


def test_sends_descriptive_user_agent(conn, settings):
    _, calls = fetch(conn, settings, {"https://a.com/": [(200, "x", HTML)]}, "https://a.com/")
    assert all(ua == "signal-scorer-test/0" for _, ua in calls)


def test_robots_disallow_blocks_fetch(conn, settings):
    routes = {"https://a.com/robots.txt": [(200, "User-agent: *\nDisallow: /private", "text/plain")]}
    with pytest.raises(RobotsDisallowed):
        fetch(conn, settings, routes, "https://a.com/private/page")


def test_disallow_query_strings_does_not_block_homepage(conn, settings):
    """Regression: fivetran.com's real robots.txt. The stdlib parser read "/?" as "/"."""
    robots = (ROOT_FIXTURES / "robots_fivetran.txt").read_text(encoding="utf-8")
    routes = {"https://fivetran.com/robots.txt": [(200, robots, "text/plain")],
              "https://fivetran.com/": [(200, "ok", HTML)]}
    result, _ = fetch(conn, settings, routes, "https://fivetran.com/")
    assert result.status == 200
    with pytest.raises(RobotsDisallowed):
        fetch(conn, settings, routes, "https://fivetran.com/search")


def test_robots_wildcards_are_understood(conn, settings):
    routes = {"https://a.com/robots.txt": [(200, "User-agent: *\nDisallow: /*.pdf$", "text/plain")],
              "https://a.com/docs/": [(200, "ok", HTML)]}
    assert fetch(conn, settings, routes, "https://a.com/docs/")[0].status == 200
    with pytest.raises(RobotsDisallowed):
        fetch(conn, settings, routes, "https://a.com/files/report.pdf")


def test_robots_rule_for_other_bots_does_not_block_us(conn, settings):
    routes = {
        "https://a.com/robots.txt": [(200, "User-agent: GPTBot\nDisallow: /", "text/plain")],
        "https://a.com/": [(200, "ok", HTML)],
    }
    result, _ = fetch(conn, settings, routes, "https://a.com/")
    assert result.status == 200


def test_robots_404_means_allowed(conn, settings):
    result, _ = fetch(conn, settings, {"https://a.com/": [(200, "ok", HTML)]}, "https://a.com/")
    assert result.status == 200  # robots.txt 404s via the default route


def test_robots_5xx_means_disallowed(conn, settings):
    routes = {"https://a.com/robots.txt": [(503, "down", "text/plain")], "https://a.com/": [(200, "ok", HTML)]}
    with pytest.raises(RobotsDisallowed):
        fetch(conn, settings, routes, "https://a.com/")


def test_retries_5xx_then_succeeds(conn, settings):
    routes = {"https://a.com/": [(503, "busy", HTML), (502, "busy", HTML), (200, "ok", HTML)]}
    result, calls = fetch(conn, settings, routes, "https://a.com/")
    assert result.status == 200
    assert [u for u, _ in calls].count("https://a.com/") == 3


def test_gives_up_after_max_retries(conn, settings):
    routes = {"https://a.com/": [(500, "broken", HTML)]}
    calls = []
    with pytest.raises(RetryableStatus):
        fetch(conn, settings, routes, "https://a.com/", calls=calls)
    assert [u for u, _ in calls].count("https://a.com/") == settings.http.max_retries


def test_404_is_not_retried_and_is_cached(conn, settings):
    result, calls = fetch(conn, settings, {}, "https://a.com/missing")
    assert result.status == 404
    assert [u for u, _ in calls].count("https://a.com/missing") == 1
    again, calls2 = fetch(conn, settings, {}, "https://a.com/missing")
    assert again.from_cache and calls2 == []


def test_per_host_interval_spaces_requests(conn, settings):
    settings.http.per_host_interval_seconds = 0.2
    routes = {f"https://a.com/{i}": [(200, "ok", HTML)] for i in range(3)}

    async def go():
        async with Fetcher(conn, settings.http, transport=make_transport(routes, [])) as f:
            start = time.monotonic()
            await asyncio.gather(*(f.get(f"https://a.com/{i}") for i in range(3)))
            return time.monotonic() - start
    # robots.txt + 3 pages = 4 requests to a.com, so at least 3 gaps of 0.2s
    assert asyncio.run(go()) >= 0.59
