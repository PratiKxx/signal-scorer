"""Stage: hiring signals from the company's public job board (Greenhouse, Lever, Ashby).

Open roles are one of the strongest public buying signals: a company hiring three SDRs is
building a sales team right now. Finding the board is the hard part, because board tokens
often differ from the domain (gong.io's Greenhouse token is "gongio").
"""
import json
import re
from collections import Counter
from dataclasses import dataclass
from urllib.parse import unquote, urljoin, urlsplit

import httpx
import yaml

from . import db
from .config import ROOT
from .errors import RetryableStatus, RobotsDisallowed, StageError
from .textutil import html_to_text

RULES = yaml.safe_load((ROOT / "config" / "hiring.yaml").read_text(encoding="utf-8"))
BUCKETS = {name: [re.compile(p, re.I) for p in pats] for name, pats in RULES["role_buckets"].items()}
TOOLS = {name: [re.compile(p, re.I) for p in pats] for name, pats in RULES["job_tools"].items()}
OTHER_ATS = {name: re.compile(p, re.I) for name, p in RULES["other_ats"].items()}

ATS_ORDER = ("greenhouse", "lever", "ashby")  # most common first, so hits come sooner
BOARD_API = {
    "greenhouse": "https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true",
    "lever": "https://api.lever.co/v0/postings/{token}?mode=json",
    "ashby": "https://api.ashbyhq.com/posting-api/job-board/{token}",
}
# Links to a board as they appear in careers-page HTML or a redirect URL.
BOARD_LINKS = {
    "greenhouse": [
        re.compile(r"greenhouse\.io/embed/job_board(?:/js)?\?for=([\w-]+)", re.I),
        re.compile(r"boards-api\.greenhouse\.io/v1/boards/([\w-]+)", re.I),
        re.compile(r"(?:job-)?boards(?:\.eu)?\.greenhouse\.io/(?!embed\b)([\w-]+)", re.I),
    ],
    "lever": [re.compile(r"(?:jobs|api)(?:\.eu)?\.lever\.co/(?:v0/postings/)?([\w.-]+)", re.I)],
    "ashby": [re.compile(r"(?:jobs\.ashbyhq\.com|api\.ashbyhq\.com/posting-api/job-board)/([\w.%-]+)", re.I)],
}
CAREERS_HREF = re.compile(r"""href=["']([^"'#]*(?:careers|jobs|join-us|work-with-us)[^"'#]*)["']""", re.I)
# Standing "tell us about yourself" posts. They stay up after a company moves to another
# ATS, so a board with nothing else on it says nothing about hiring.
EVERGREEN = re.compile(r"general (?:interest|application)|talent (?:community|network|pool)|"
                       r"(?:open|spontaneous|speculative|future) (?:application|opportunit)|"
                       r"don.?t see (?:a|the|your)", re.I)
NAME_NOISE = {"inc", "labs", "hq", "ai", "io", "the", "co", "technologies", "software", "security"}


@dataclass
class Job:
    title: str
    text: str


# --- finding the board ----------------------------------------------------------------

def board_token_candidates(domain: str, company_name: str | None) -> list[str]:
    """Likely board tokens, best guesses first. Companies pick tokens by hand, so these
    are patterns seen in practice: the domain label, the domain without dots (gongio),
    the company name squashed or hyphenated, and prefixes/suffixes like get-/-hq removed."""
    label = domain.split(".")[0]
    candidates = [label, domain.replace(".", "")]
    if company_name:
        words = re.findall(r"[a-z0-9]+", company_name.lower())
        core = [w for w in words if w not in NAME_NOISE]
        candidates += ["".join(words), "-".join(words), "".join(core)]
    for prefix in ("get", "try", "join", "use"):
        if label.startswith(prefix) and len(label) > len(prefix) + 2:
            candidates.append(label[len(prefix):])
    for suffix in ("hq", "app", "labs", "inc"):
        if label.endswith(suffix) and len(label) > len(suffix) + 2:
            candidates.append(label[: -len(suffix)])
    return list(dict.fromkeys(c for c in candidates if len(c) >= 2))  # dedupe, keep order


def find_board_link(text: str) -> tuple[str, str] | None:
    """(ats, token) for the first job-board link in some HTML or a URL."""
    for ats, patterns in BOARD_LINKS.items():
        for pattern in patterns:
            match = pattern.search(text)
            if match:
                return ats, unquote(match.group(1))
    for vendor, pattern in OTHER_ATS.items():
        if pattern.search(text):
            return "other", vendor
    return None


def careers_links(markup: str, base_url: str, domain: str) -> list[str]:
    """Careers-looking links that stay on the company's own site (incl. careers.domain)."""
    links = []
    for href in CAREERS_HREF.findall(markup):
        url = urljoin(base_url, href)
        host = urlsplit(url).hostname or ""
        if host == domain or host.endswith("." + domain):
            links.append(url.split("?")[0])
    return list(dict.fromkeys(links))


def parse_jobs(ats: str, payload) -> tuple[list[Job], set[str]]:
    """Normalize each ATS's JSON into Jobs, plus any company names the board states."""
    if ats == "greenhouse":
        jobs = [Job(j["title"], html_to_text(j.get("content", ""))) for j in payload["jobs"]]
        return jobs, {j["company_name"] for j in payload["jobs"] if j.get("company_name")}
    if ats == "lever":
        jobs = []
        for j in payload:
            lists = " ".join(html_to_text(item.get("content", "")) for item in j.get("lists", []))
            jobs.append(Job(j["text"], " ".join([j.get("descriptionPlain", ""), lists, j.get("additionalPlain", "")])))
        return jobs, set()
    listed = [j for j in payload["jobs"] if j.get("isListed", True)]  # ashby
    return [Job(j["title"], j.get("descriptionPlain") or "") for j in listed], set()


async def fetch_board(ctx, ats: str, token: str) -> tuple[list[Job], set[str]] | None:
    """None means "no board with this token" (404). Anything else unexpected is an error,
    not a silent miss, so a changed API shows up in the run log."""
    url = BOARD_API[ats].format(token=token)
    r = await ctx.fetcher.get(url)
    if r.status == 404:
        return None
    if r.status != 200:
        raise StageError(f"{ats} board API returned HTTP {r.status} for {url}")
    try:
        return parse_jobs(ats, json.loads(r.text))
    except (json.JSONDecodeError, KeyError, TypeError) as e:
        raise StageError(f"unexpected {ats} response shape from {url}: {type(e).__name__}: {e}")


def board_belongs_to(account, names: set[str], jobs: list[Job]) -> str | None:
    """Evidence that a guessed board is this company's, or None. Guessing "front" could
    hit some other company's board; we only trust a guess if the board's stated company
    name, or the text of its postings, names this company."""
    wanted = {account.domain.split(".")[0]}
    if account.company_name:
        wanted.add(account.company_name.lower())
    for stated in names:
        squashed = re.sub(r"[^a-z0-9]", "", stated.lower())
        if any(re.sub(r"[^a-z0-9]", "", w) in squashed for w in wanted):
            return f"board's company_name is {stated!r}"
    for job in jobs[:25]:
        for w in wanted:
            if re.search(rf"\b{re.escape(w)}\b", job.text, re.I):
                return f"posting {job.title!r} mentions {w!r}"
    return None


def real_roles(jobs: list[Job]) -> int:
    return sum(not EVERGREEN.search(job.title) for job in jobs)


async def scan_careers_pages(ctx, account) -> tuple[str, str, str] | None:
    """(ats, token_or_vendor, where_found). Looks at the homepage, then up to 4 careers
    pages. Also checks where a careers URL redirects to: careers.x.com -> jobs.lever.co/x."""
    pages: list[str] = []
    home = db.get_result(ctx.conn, account.domain, "homepage")
    if home:
        r = await ctx.fetcher.get(home["requested_url"])
        hit = find_board_link(r.text)
        if hit:
            return (*hit, home["final_url"])
        pages += careers_links(r.text, home["final_url"], account.domain)
        base = home["final_url"].rstrip("/")
    else:
        base = f"https://{account.domain}"
    pages += [f"{base}/careers", f"{base}/jobs"]
    for url in list(dict.fromkeys(pages))[:4]:
        try:
            r = await ctx.fetcher.get(url)
        except (httpx.HTTPError, RetryableStatus, RobotsDisallowed):
            continue
        if r.status >= 400:
            continue
        hit = find_board_link(r.final_url) or find_board_link(r.text)
        if hit:
            return (*hit, url)
    return None


# --- turning jobs into signals --------------------------------------------------------

def bucket_for(title: str) -> str:
    for bucket, patterns in BUCKETS.items():
        if any(p.search(title) for p in patterns):
            return bucket
    return "other"


def tool_mentions_in(job: Job, own_label: str) -> tuple[set[str], dict[str, set[tuple[str, str]]]]:
    """(tools named in the title, tool -> {(40 chars before, 40 chars after)} per mention in
    the description). Skips the company itself (Gong's own postings say "Gong")."""
    text = " ".join(job.text.lower().split())
    in_title, contexts = set(), {}
    for tool, patterns in TOOLS.items():
        if re.sub(r"[^a-z0-9]", "", tool.lower()) == own_label:
            continue
        for pattern in patterns:
            if pattern.search(job.title):
                in_title.add(tool)
            for m in pattern.finditer(text):
                contexts.setdefault(tool, set()).add(
                    ("before:" + text[max(0, m.start() - 40): m.start()], "after:" + text[m.end(): m.end() + 40]))
    return in_title, contexts


def count_tool_mentions(jobs: list[Job], own_label: str, share: float = 0.4, min_buckets: int = 3) -> Counter:
    """How many postings mention each tool, ignoring company template text.

    "Customers including ... Salesforce rely on Grafana Labs" sits in all 140 Grafana
    postings, and Intercom's postings say "join Salesforce" (its parent company). Those
    aren't tool requirements. Template text keeps the same words on at least one side of
    the mention, and it repeats across UNRELATED roles. A requirement ("manage your sales
    pipeline in Salesforce") can repeat too, but only within one role family (all the AE
    postings). So a mention is template if the 40 characters before or after it appear in
    >= 40% of postings AND in postings from >= 3 different role buckets.
    """
    per_job = [(bucket_for(job.title), *tool_mentions_in(job, own_label)) for job in jobs]
    seen_in: Counter = Counter()
    buckets_of: dict[str, set[str]] = {}
    for bucket, _, contexts in per_job:
        for side in {s for pairs in contexts.values() for pair in pairs for s in pair}:
            seen_in[side] += 1
            buckets_of.setdefault(side, set()).add(bucket)

    def is_template(side: str) -> bool:
        return seen_in[side] >= share * len(jobs) and len(buckets_of[side]) >= min_buckets

    counts = Counter()
    for _, in_title, contexts in per_job:
        real = set(in_title)
        for tool, pairs in contexts.items():
            if any(not is_template(before) and not is_template(after) for before, after in pairs):
                real.add(tool)
        counts.update(real)
    return counts


def summarize(account, ats, token, jobs, method, confidence, evidence) -> dict:
    buckets = Counter({b: 0 for b in [*BUCKETS, "other"]})
    examples: dict[str, list[str]] = {}
    for job in jobs:
        bucket = bucket_for(job.title)
        buckets[bucket] += 1
        examples.setdefault(bucket, [])
        if len(examples[bucket]) < 5:
            examples[bucket].append(job.title)
    tools = count_tool_mentions(jobs, own_label=account.domain.split(".")[0])
    return {
        "ats": ats, "board_token": token, "method": method, "confidence": confidence,
        "evidence": evidence, "board_url": BOARD_API[ats].format(token=token),
        "total_roles": len(jobs), "roles_by_bucket": dict(buckets),
        "example_titles": examples, "tool_mentions": dict(tools.most_common()),
    }


def not_found(method: str, evidence: str, ats: str | None = None, vendor: str | None = None) -> dict:
    """No readable board. ats=None means "unknown", which is NOT the same as "no jobs"."""
    return {"ats": ats, "ats_vendor": vendor, "board_token": None, "method": method,
            "confidence": 0.9 if ats else 0.0, "evidence": evidence, "total_roles": None,
            "roles_by_bucket": None, "example_titles": {}, "tool_mentions": {}}


async def guess_boards(ctx, account) -> tuple[list[tuple], tuple | None]:
    """(boards that name this company, first board that doesn't), at most one confirmed board
    per ATS. Every ATS is checked, because the first match can be wrong: Nooks left one
    "General Interest Application" on Greenhouse after moving to Ashby, and the Greenhouse
    board "profound" is ProFound, a life-science company, not tryprofound.com."""
    confirmed, unconfirmed = [], None
    for ats in ATS_ORDER:
        for token in board_token_candidates(account.domain, account.company_name):
            try:
                board = await fetch_board(ctx, ats, token)
            except (StageError, httpx.HTTPError, RetryableStatus, RobotsDisallowed):
                if confirmed:  # a second opinion we couldn't get must not lose a good board
                    break
                raise
            if board is None:
                continue
            jobs, names = board
            why = board_belongs_to(account, names, jobs)
            if why and real_roles(jobs):
                confirmed.append((ats, token, jobs, why))
                break
            if not real_roles(jobs):
                jobs = []
            unconfirmed = unconfirmed or (ats, token, jobs)
    return confirmed, unconfirmed


async def fetch_hiring(account, ctx) -> dict:
    """1) guess tokens on every ATS; trust a guess only if the board names this company;
    2) if none or several do, scan careers pages for a board link;
    3) otherwise take the busiest confirmed board, or an unconfirmed guess, at low confidence."""
    confirmed, unconfirmed = await guess_boards(ctx, account)
    if len(confirmed) == 1:
        ats, token, jobs, why = confirmed[0]
        return summarize(account, ats, token, jobs, "guess_confirmed", 0.85, why)

    found = await scan_careers_pages(ctx, account)
    if found and found[0] in BOARD_API:
        ats, token, where = found
        board = await fetch_board(ctx, ats, token)
        if board:
            return summarize(account, ats, token, board[0], "careers_page", 0.95, f"board link on {where}")
    if confirmed:
        ats, token, jobs, why = max(confirmed, key=lambda c: real_roles(c[2]))
        others = ", ".join(f"{c[0]} '{c[1]}' ({real_roles(c[2])})" for c in confirmed if c[0] != ats)
        return summarize(account, ats, token, jobs, "guess_ambiguous", 0.6,
                         f"{why}; most open roles of {len(confirmed)} matching boards, also {others}")
    if found and found[0] == "other":
        return not_found("careers_page", f"{found[1]} link on {found[2]}", ats="other", vendor=found[1])
    if unconfirmed and unconfirmed[2]:
        ats, token, jobs = unconfirmed
        return summarize(account, ats, token, jobs, "guess_unconfirmed", 0.5,
                         "a board exists for this token but nothing on it names the company")
    if unconfirmed:
        # An empty board we only guessed at is usually one the company stopped using.
        # Reporting it as "0 open roles" would wrongly read as "not hiring".
        return not_found("not_found", f"only an empty {unconfirmed[0]} board '{unconfirmed[1]}' "
                                      "(likely stale); no board link on careers pages")
    return not_found("not_found", "no board found by token guesses or on careers pages")
