"""Compare the pipeline's output with hand labels and write out/eval_report.md.

What's measured is the machine alone: every record is rebuilt with no review corrections,
so fixing a field by hand can never make the accuracy number look better. Every rate comes
with a 95% Wilson interval, because with ~84 labels the uncertainty is as important as the
number itself.
"""
import csv
import math
from collections import Counter
from pathlib import Path

from . import db
from .enrich import build_record
from .heldout import LABELS
from .ingest import normalize_domain
from .models import Ats, BusinessModel, EmployeeBand, Industry, Tier
from .scoring import load_icp, score

DEV_SET = LABELS.parent.parent / "sample_accounts.csv"
LABEL_VALUES = {
    "industry": [e.value for e in Industry],
    "employee_band": [e.value for e in EmployeeBand],
    "business_model": [e.value for e in BusinessModel],
    "ats": [e.value for e in Ats],
    "tier": [e.value for e in Tier],
}
LLM_FIELDS = ("industry", "employee_band", "business_model")
CHECK_OUTCOMES = ("missing_evidence", "evidence_not_found")  # nulled by OUR evidence check
UNSURE = "unsure"  # labeler looked and couldn't tell: skipped for that field, like a blank


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float] | None:
    """95% Wilson score interval for k successes in n trials. Unlike p +/- 1.96*SE it
    stays inside [0, 1] and behaves sensibly at small n and at 0% or 100%."""
    if n == 0:
        return None
    p = k / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def rate(k: int, n: int) -> dict:
    return {"k": k, "n": n, "p": k / n if n else None, "ci": wilson(k, n)}


# --- inputs ---------------------------------------------------------------------------

def load_labels(path: Path) -> dict[str, dict]:
    """{domain: {column: value or None}}. Blank (not labeled) and 'unsure' (looked, couldn't
    tell) are both skipped for that field; 'unsure' is counted in the report. Any value off the fixed lists is an error, which also catches Excel turning
    '1-10' into '10-Jan'. A dev-set domain in the labels is an error: that would leak."""
    with DEV_SET.open(newline="", encoding="utf-8-sig") as f:
        dev = {normalize_domain(r["domain"]) for r in csv.DictReader(f)}
    labels, problems = {}, []
    with path.open(newline="", encoding="utf-8-sig") as f:
        for line_no, row in enumerate(csv.DictReader(f), start=2):
            domain = normalize_domain(row.get("domain"))
            if not domain:
                problems.append(f"line {line_no}: bad domain {row.get('domain')!r}")
                continue
            if domain in dev:
                problems.append(f"line {line_no}: {domain} is in the dev set")
            values = {}
            for column, allowed in LABEL_VALUES.items():
                v = (row.get(column) or "").strip()
                if v and v != UNSURE and v not in allowed:
                    problems.append(f"line {line_no} ({domain}): {column}={v!r} is not one of {allowed}")
                values[column] = v or None
            labels[domain] = values
    if problems:
        raise ValueError("; ".join(problems[:20]) + (f" (+{len(problems) - 20} more)" if len(problems) > 20 else ""))
    return labels


def machine_output(conn, domain: str, icp: dict) -> dict:
    """What the pipeline produced for one account, before any human correction, with the
    reason for every null."""
    research = db.get_result(conn, domain, "research")
    hiring = db.get_result(conn, domain, "hiring")
    if db.get_result(conn, domain, "enrich") is None:
        return {"ran": False}
    record = build_record(conn, domain, None, overrides={})
    out = {"ran": True, "cost_usd": (research or {}).get("cost_usd")}
    for f in LLM_FIELDS:
        value = record["fields"][f]["value"]
        rf = (research or {}).get("fields", {}).get(f, {})
        out[f] = {"value": value,
                  "null_reason": None if value is not None else rf.get("outcome", "no_research"),
                  "model_value": rf.get("model_value")}
    ats = (hiring or {}).get("ats")
    out["ats"] = {"value": ats, "null_reason": None if ats else ("not_found" if hiring else "hiring_failed")}
    s = score(record, icp)
    out["tier"] = {"value": s["tier"], "null_reason": None, "provisional": s["provisional"]}
    return out


# --- metrics --------------------------------------------------------------------------

def field_metrics(pairs: list[tuple[str, dict]]) -> dict:
    """pairs = [(label, machine_field)] for accounts that have a label for this field."""
    n = len(pairs)
    answered = [(lab, m) for lab, m in pairs if m["value"] is not None]
    correct = sum(1 for lab, m in answered if m["value"] == lab)
    nulls = Counter(m["null_reason"] for lab, m in pairs if m["value"] is None)
    out = {
        "labeled": n,
        "accuracy": rate(correct, n),                       # a null counts as not correct
        "accuracy_when_answered": rate(correct, len(answered)),
        "null_rate": rate(n - len(answered), n),
        "wrong_rate": rate(len(answered) - correct, n),     # answered, and wrong
        "null_reasons": dict(nulls),
    }
    nulled_by_check = [(lab, m) for lab, m in pairs if m.get("null_reason") in CHECK_OUTCOMES]
    if nulled_by_check:
        out["check"] = {"nulled": len(nulled_by_check),
                        "model_was_right": sum(1 for lab, m in nulled_by_check if m["model_value"] == lab)}
    return out


def confusion(pairs: list[tuple[str, dict]], values: list[str]) -> dict:
    cols = values + ["null"]
    matrix = {lab: {c: 0 for c in cols} for lab in values}
    for lab, m in pairs:
        matrix[lab][m["value"] if m["value"] is not None else "null"] += 1
    return {"rows": values, "cols": cols, "cells": matrix}


def evaluate(conn, labels: dict[str, dict]) -> dict:
    icp = load_icp()
    machine = {d: machine_output(conn, d, icp) for d in labels}
    not_run = sorted(d for d, m in machine.items() if not m["ran"])
    metrics = {"accounts_labeled": sum(1 for v in labels.values() if any(v.values())),
               "accounts_in_label_file": len(labels), "not_run": not_run, "fields": {}}
    for f in LABEL_VALUES:
        pairs = [(lab[f], machine[d][f] if machine[d]["ran"] else {"value": None, "null_reason": "not_run"})
                 for d, lab in labels.items() if lab[f] and lab[f] != UNSURE]
        metrics["fields"][f] = field_metrics(pairs)
        metrics["fields"][f]["unsure"] = sum(1 for lab in labels.values() if lab[f] == UNSURE)
        if f in ("tier", "employee_band"):
            metrics["fields"][f]["confusion"] = confusion(pairs, LABEL_VALUES[f])
        if f == "tier":
            order = {"A": 0, "B": 1, "C": 2}
            near = sum(1 for lab, m in pairs if lab == m["value"] or
                       (lab in order and m["value"] in order and abs(order[lab] - order[m["value"]]) == 1))
            metrics["fields"][f]["within_one_tier"] = rate(near, len(pairs))
            metrics["fields"][f]["provisional"] = sum(1 for _, m in pairs if m.get("provisional"))
        if f == "ats":
            not_found = [lab for lab, m in pairs if m["null_reason"] == "not_found"]
            metrics["fields"][f]["not_found_rate"] = rate(len(not_found), len(pairs))
            metrics["fields"][f]["not_found_labeled_none"] = sum(1 for lab in not_found if lab == "none")
    costs = [m["cost_usd"] for m in machine.values() if m["ran"] and m["cost_usd"] is not None]
    metrics["cost"] = {"accounts": len(costs), "total": sum(costs),
                       "per_account": sum(costs) / len(costs) if costs else None}
    return metrics


# --- report ---------------------------------------------------------------------------

def pct(r: dict) -> str:
    if r["p"] is None:
        return "n/a"
    lo, hi = r["ci"]
    return f"{100 * r['p']:.0f}% ({r['k']}/{r['n']}; 95% CI {100 * lo:.0f}-{100 * hi:.0f}%)"


def render(m: dict) -> str:
    lines = ["# Evaluation report", "",
             f"Labeled accounts: {m['accounts_labeled']} of {m['accounts_in_label_file']} in "
             "`data/labels/ground_truth.csv` (the held-out test set; nothing was tuned on it).",
             "Machine output is rebuilt **without review corrections**, so this measures the pipeline alone.", ""]
    if m["accounts_labeled"] == 0:
        return "\n".join(lines + ["## Results", "", "**Pending labels.** No labels yet, so there are no numbers to report."])
    if m["not_run"]:
        lines += [f"Not yet run through the pipeline (counted as null): {len(m['not_run'])} account(s).", ""]
    n_ex = max(f["labeled"] for f in m["fields"].values())
    half = 1.96 * math.sqrt(0.25 / n_ex) * 100 if n_ex else 0
    lines += ["**Read the intervals before the point estimates.** With about "
              f"{n_ex} labels per field, a 95% interval spans roughly +/-{half:.0f} points around 50% "
              "(narrower near 0% or 100%). Differences smaller than that are not evidence of anything.", ""]

    lines += ["## Accuracy by field", "",
              "| field | labeled | accuracy (null = wrong) | accuracy when it answered | null rate | wrong-answer rate |",
              "|---|---|---|---|---|---|"]
    for f, fm in m["fields"].items():
        lines.append(f"| {f} | {fm['labeled']} | {pct(fm['accuracy'])} | {pct(fm['accuracy_when_answered'])} | "
                     f"{pct(fm['null_rate'])} | {pct(fm['wrong_rate'])} |")

    unsure = {f: fm["unsure"] for f, fm in m["fields"].items() if fm.get("unsure")}
    if unsure:
        lines += ["", "Labeled `unsure` (skipped, not counted in any rate): "
                  + ", ".join(f"{f} {n}" for f, n in unsure.items())]
    lines += ["", "## Why fields were null", "",
              "`missing_evidence` and `evidence_not_found` are nulls made by our evidence check (the model gave a "
              "value with no quote, or a quote that isn't in the source). `abstained` means the model itself said "
              "null.", ""]
    for f in LLM_FIELDS:
        fm = m["fields"][f]
        reasons = ", ".join(f"{k}: {v}" for k, v in sorted(fm["null_reasons"].items())) or "none"
        lines.append(f"- **{f}**: {reasons}")
        if "check" in fm:
            c = fm["check"]
            lines.append(f"  - the evidence check nulled {c['nulled']}; the model's discarded answer was right in "
                         f"{c['model_was_right']} of them and wrong in {c['nulled'] - c['model_was_right']}")
    a = m["fields"]["ats"]
    lines += ["", "## ATS detection", "",
              f"- Board not found: {pct(a['not_found_rate'])}",
              f"- Of those, labeled `none` (no jobs listed, so not finding a board was right): "
              f"{a['not_found_labeled_none']}",
              f"- Accuracy where a board was named: {pct(a['accuracy_when_answered'])}"]

    t = m["fields"]["tier"]
    lines += ["", "## Tier agreement", "",
              f"- Exact: {pct(t['accuracy'])}",
              f"- Within one tier (A/B/C only; DQ must match exactly): {pct(t['within_one_tier'])}",
              f"- Machine tiers marked provisional (some inputs unknown): {t['provisional']}", ""]
    for f in ("tier", "employee_band"):
        cm = m["fields"][f]["confusion"]
        lines += [f"### Confusion matrix: {f} (rows = your label, columns = machine)", "",
                  "| label \\ machine | " + " | ".join(cm["cols"]) + " |",
                  "|---|" + "---|" * len(cm["cols"])]
        for r in cm["rows"]:
            lines.append(f"| **{r}** | " + " | ".join(str(cm["cells"][r][c]) for c in cm["cols"]) + " |")
        lines.append("")

    c = m["cost"]
    if c["per_account"] is not None:
        lines += ["## Cost", "",
                  f"LLM research on {c['accounts']} test accounts: ${c['total']:.2f} total, "
                  f"${c['per_account']:.4f} per account, ${100 * c['per_account']:.2f} per 100 accounts. "
                  "Job boards, homepages and HubSpot cost nothing.", ""]
    return "\n".join(lines)


def slice_metrics(conn, labels: dict[str, dict]) -> dict:
    """ATS detection on the random slice: only the hiring stage matters here."""
    pairs = []
    for d, lab in labels.items():
        if not lab["ats"] or lab["ats"] == UNSURE:
            continue
        hiring = db.get_result(conn, d, "hiring")
        if hiring is None:
            reason = "not_run" if db.latest_status(conn, d, "hiring") is None else "hiring_failed"
            pairs.append((lab["ats"], {"value": None, "null_reason": reason}))
        else:
            ats = hiring.get("ats")
            pairs.append((lab["ats"], {"value": ats, "null_reason": None if ats else "not_found"}))
    m = field_metrics(pairs)
    m["not_found_rate"] = rate(sum(1 for _, x in pairs if x["null_reason"] == "not_found"), len(pairs))
    m["not_found_labeled_none"] = sum(1 for lab, x in pairs if x["null_reason"] == "not_found" and lab == "none")
    m["confusion"] = confusion(pairs, LABEL_VALUES["ats"])
    m["unsure"] = sum(1 for lab in labels.values() if lab["ats"] == UNSURE)
    return m


def render_slice(m: dict, test_ats: dict | None) -> str:
    lines = ["", "## ATS detection on the random slice", "",
             "30 B2B companies drawn at random from the Y Combinator directory (docs/ats_slice.md), "
             "not chosen for their job board. The test set was sourced from companies known to use "
             "Greenhouse or Lever, so this is the fairer ATS number.", ""]
    if m["labeled"] == 0:
        return "\n".join(lines + ["**Pending labels.**"])
    lines += [f"- Accuracy (not found = wrong): {pct(m['accuracy'])}",
              f"- Accuracy where a board was named: {pct(m['accuracy_when_answered'])}",
              f"- Board not found: {pct(m['not_found_rate'])}; of those, labeled `none`: {m['not_found_labeled_none']}"]
    if test_ats and test_ats["labeled"]:
        lines.append(f"- For comparison, test set accuracy (not found = wrong): {pct(test_ats['accuracy'])}")
    cm = m["confusion"]
    lines += ["", "| label \\ machine | " + " | ".join(cm["cols"]) + " |", "|---|" + "---|" * len(cm["cols"])]
    for r in cm["rows"]:
        lines.append(f"| **{r}** | " + " | ".join(str(cm["cells"][r][c]) for c in cm["cols"]) + " |")
    return "\n".join(lines)


def run(conn, labels_path: Path, out_path: Path, slice_path: Path | None = None) -> str:
    metrics = evaluate(conn, load_labels(labels_path))
    report = render(metrics)
    messages = ([f"Evaluated {metrics['accounts_labeled']} labeled test account(s)."] if metrics["accounts_labeled"]
                else ["Pending labels: data/labels/ground_truth.csv has no labels yet. Nothing to measure."])
    if slice_path is not None and slice_path.exists():
        sm = slice_metrics(conn, load_labels(slice_path))
        report += "\n" + render_slice(sm, metrics["fields"]["ats"] if metrics["accounts_labeled"] else None)
        messages.append(f"ATS slice: {sm['labeled']} labeled." if sm["labeled"]
                        else "ATS slice: pending labels (data/labels/ats_slice.csv).")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(report, encoding="utf-8")
    return " ".join(messages)
