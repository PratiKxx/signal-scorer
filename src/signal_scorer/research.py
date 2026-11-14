"""Stage: LLM research. Claude reads the homepage text plus our signals and returns
structured fields, each with a confidence and the exact quote it came from.

The rule that makes the output trustworthy: no quote, no value. Every quote is checked
against the text we actually sent; if it isn't there, the field is nulled, however
confident the model was. The LLM never scores; it only extracts.
"""
import hashlib
import html
import json
import re

from pydantic import BaseModel, ValidationError

from . import db
from .errors import StageError, StageSkipped
from .models import BusinessModel, EmployeeBand, Industry
from .textutil import html_to_text

FIELDS = ("industry", "employee_band", "business_model", "description")
ALLOWED = {
    "industry": [e.value for e in Industry],
    "employee_band": [e.value for e in EmployeeBand],
    "business_model": [e.value for e in BusinessModel],
    "description": None,  # free text
}
FALLBACK_BETA = "server-side-fallback-2026-07-01"

SYSTEM = """You extract facts about one company from the EVIDENCE the user provides.

Hard rules:
- Use only the evidence. Do not use anything you already know about the company, even if you recognize it.
- For every field return: value, confidence (0 to 1), and evidence: an exact quote, copied character for character from the evidence, that supports the value (one sentence or phrase, under 40 words).
- If the evidence does not support a value, return value null, evidence null, confidence 0. A null is a correct answer. A guess is a wrong answer.

Fields:
- industry: the company's primary product, by what the homepage headline sells and who buys it, not by the technology it uses (an "AI-powered sales tool" is sales_marketing). One of:
  sales_marketing (CRM, sales engagement, revenue intelligence, marketing automation, ad tech, customer messaging)
  customer_support (help desk, customer service, contact center, experience/survey management)
  developer_tools (bought by engineering teams: CI/CD, hosting, developer APIs, observability, feature flags, code search)
  data_ai (databases, data pipelines, warehouses, product analytics, BI, ML/AI model platforms)
  security (cybersecurity, identity and access, compliance automation)
  fintech (payments, banking, lending, spend management, investing, crypto, insurance tech; payments sold via API too)
  hr_workforce (HR, payroll, benefits, recruiting, performance management)
  productivity_collaboration (work management, docs, file storage, chat and video, design tools, scheduling, forms, enterprise search, no-code builders, automation)
  healthcare, commerce_marketplaces (e-commerce, point of sale, marketplaces, delivery, travel, ticketing), education,
  transportation_logistics, media_social (social, streaming, gaming, publishing), hardware_devices (the main product is physical), other.
  If the headline names a buyer ("for sales teams", "for developers"), use that buyer's category.
- employee_band: 1-10, 11-50, 51-200, 201-1000, 1000+. ONLY from an explicit statement of the company's own headcount ("500+ employees", "a team of 40"). Customer counts, user counts, office counts and open-job counts are NOT headcount; return null.
- business_model: B2B (organizations pay; freemium tools people use for work count as B2B), B2C (individuals pay for personal use; consumer marketplaces count as B2C), both (separate named consumer and business offerings, each a real product line).
- description: one sentence, at most 25 words, in your own words: what the company sells and to whom. Its evidence is the quote it is based on."""


def _answer_schema() -> dict:
    def nullable(schema: dict) -> dict:
        return {"anyOf": [schema, {"type": "null"}]}

    def field(value_schema: dict) -> dict:
        return {"type": "object", "additionalProperties": False,
                "required": ["value", "confidence", "evidence"],
                "properties": {"value": nullable(value_schema), "confidence": {"type": "number"},
                               "evidence": nullable({"type": "string"})}}

    props = {name: field({"type": "string", "enum": allowed} if allowed else {"type": "string"})
             for name, allowed in ALLOWED.items()}
    return {"type": "object", "additionalProperties": False, "required": list(FIELDS), "properties": props}


ANSWER_SCHEMA = _answer_schema()


class FieldAnswer(BaseModel):
    value: str | None
    confidence: float
    evidence: str | None


class ResearchAnswer(BaseModel):
    industry: FieldAnswer
    employee_band: FieldAnswer
    business_model: FieldAnswer
    description: FieldAnswer


# --- evidence check -------------------------------------------------------------------

_SAME = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"', "–": "-",
                       "—": "-", " ": " ", "…": "..."})


def normalize(text: str) -> str:
    """Lowercase, unescape HTML, straighten curly quotes/dashes, collapse whitespace, so a
    real quote isn't rejected for formatting ("Teams’" vs "Teams'", line breaks)."""
    return " ".join(html.unescape(text).translate(_SAME).lower().split())


def quote_in(quote: str, source: str) -> bool:
    """True if the quote appears in the source. Models often trim a quote with "..." or
    wrap it in quotation marks; each piece between "..." must appear on its own."""
    pieces = [p.strip(" \"'.,;:") for p in normalize(quote).split("...")]
    pieces = [p for p in pieces if len(p) >= 3]
    norm_source = normalize(source)
    return bool(pieces) and all(p in norm_source for p in pieces)


def validate(answer: ResearchAnswer, source: str) -> dict:
    """Per field: the value we keep and why. outcome is one of
    ok | abstained (model said null) | invalid_value | missing_evidence | evidence_not_found.
    `model_value` keeps what the model said, so the eval can measure what the check caught."""
    out = {}
    for name in FIELDS:
        a: FieldAnswer = getattr(answer, name)
        allowed = ALLOWED[name]
        if a.value is None:
            outcome = "abstained"
        elif allowed is not None and a.value not in allowed:
            outcome = "invalid_value"
        elif not (a.evidence or "").strip():
            outcome = "missing_evidence"
        elif not quote_in(a.evidence, source):
            outcome = "evidence_not_found"
        else:
            outcome = "ok"
        kept = outcome == "ok"
        out[name] = {"value": a.value if kept else None,
                     "confidence": max(0.0, min(1.0, a.confidence)) if kept else 0.0,
                     "evidence": a.evidence, "outcome": outcome, "model_value": a.value}
    return out


# --- building the input ---------------------------------------------------------------

def build_evidence(account, home: dict, page_text: str, hiring: dict | None, tech: dict | None,
                   max_chars: int) -> tuple[str, bool]:
    """Everything the model may quote from, as one text block. Returns (text, truncated).
    We never cut silently: the result records whether the homepage text was shortened."""
    truncated = len(page_text) > max_chars
    lines = [f"Company domain: {account.domain}"]
    if account.company_name:
        lines.append(f"Company name: {account.company_name}")
    lines.append(f"Homepage title: {home.get('title') or '(none)'}")
    lines.append(f"Homepage meta description: {home.get('meta_description') or '(none)'}")
    if hiring and hiring.get("total_roles"):
        titles = [t for ts in hiring["example_titles"].values() for t in ts]
        lines.append(f"Open roles: {hiring['total_roles']}. Example job titles: " + "; ".join(titles))
    if tech and tech.get("tools"):
        lines.append("Tools detected on homepage: " + ", ".join(t["name"] for t in tech["tools"]))
    lines.append("Homepage text:\n" + page_text[:max_chars])
    return "\n".join(lines), truncated


# --- the API call ---------------------------------------------------------------------

def cost_usd(llm_settings, model: str, input_tokens: int, output_tokens: int) -> float:
    price = llm_settings.price_for(model)
    return (input_tokens * price.input + output_tokens * price.output) / 1_000_000


async def research_company(account, ctx) -> dict:
    if ctx.llm is None:
        raise StageSkipped("no ANTHROPIC_API_KEY in .env")
    s = ctx.settings.llm
    home = db.get_result(ctx.conn, account.domain, "homepage")
    if not home:
        raise StageError("no homepage result")
    page = await ctx.fetcher.get(home["requested_url"])
    evidence, truncated = build_evidence(
        account, home, html_to_text(page.text),
        db.get_result(ctx.conn, account.domain, "hiring"),
        db.get_result(ctx.conn, account.domain, "techstack"), s.max_input_chars)

    # Same model + byte-identical evidence = same question: reuse the stored answer instead
    # of paying again. Any change to the homepage, signals or model asks afresh.
    evidence_sha = hashlib.sha256(f"{s.model}\n{SYSTEM}\n{evidence}".encode("utf-8")).hexdigest()
    previous = db.get_result(ctx.conn, account.domain, "research")
    if previous and previous.get("evidence_sha") == evidence_sha and not ctx.fetcher.refresh:
        return previous

    # Worst case: ~1 token per 3 characters in, every allowed output token used.
    # Reserve only once we hold an API slot: reserving while queued made 27 waiting
    # accounts hold $2.70 of reservations for 4 running calls, and stopped the run early.
    estimate = cost_usd(s, s.model, (len(SYSTEM) + len(evidence)) // 3, s.max_tokens)
    async with ctx.llm_slots:
        ctx.budget.reserve(estimate)  # raises BudgetExceeded -> stage skipped, run stops
        actual = 0.0
        try:
            response = await ctx.llm.beta.messages.create(
                model=s.model,
                max_tokens=s.max_tokens,
                betas=[FALLBACK_BETA],
                fallbacks="default",  # on a safety refusal, the API retries on a fallback model
                output_config={"effort": s.effort,
                               "format": {"type": "json_schema", "schema": ANSWER_SCHEMA}},
                system=SYSTEM,
                messages=[{"role": "user", "content": f"EVIDENCE:\n{evidence}"}],
            )
            usage = response.usage
            actual = cost_usd(s, response.model, usage.input_tokens, usage.output_tokens)
        finally:
            ctx.budget.settle(estimate, actual)

    if response.stop_reason == "refusal":
        category = response.stop_details.category if response.stop_details else None
        raise StageError(f"model refused (category: {category})")
    if response.stop_reason == "max_tokens":
        raise StageError(f"hit max_tokens={s.max_tokens} before finishing the JSON")
    text = next((b.text for b in response.content if b.type == "text"), "")
    try:
        answer = ResearchAnswer.model_validate(json.loads(text))
    except (json.JSONDecodeError, ValidationError) as e:
        raise StageError(f"model output failed validation: {e}") from e

    return {
        "model": response.model,
        "evidence_sha": evidence_sha,
        "fields": validate(answer, evidence),
        "input_chars": len(evidence),
        "homepage_text_truncated": truncated,
        "usage": {"input_tokens": usage.input_tokens, "output_tokens": usage.output_tokens},
        "cost_usd": round(actual, 6),
    }
