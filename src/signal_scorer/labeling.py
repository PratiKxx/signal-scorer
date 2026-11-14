"""Logic for the blind labeling tool (the UI is app/label_app.py).

Blindness is the whole point: this module reads only the label CSVs and the rubric. It
never imports the database, pipeline, HubSpot or evaluation code, and never opens out/
(tests/test_labeling.py checks that, including every module it imports indirectly).
"""
import csv
import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote_plus

from .models import Ats, BusinessModel, EmployeeBand, Industry, Tier

ROOT = Path(__file__).resolve().parents[2]
UNSURE = "unsure"   # "I looked and couldn't tell"; evaluate skips it like a blank
NOT_SET = ""        # not labeled yet


def label_dir() -> Path:
    """SIGNAL_SCORER_LABEL_DIR lets tests use a scratch folder instead of the real labels."""
    return Path(os.environ.get("SIGNAL_SCORER_LABEL_DIR") or ROOT / "data" / "labels")


def rubric_path() -> Path:
    return ROOT / "docs" / "labeling_rubric.md"


@dataclass(frozen=True)
class LabelFile:
    name: str
    filename: str
    fields: tuple[str, ...]   # the columns to label, in display order


FILES = {
    "Test set (84 accounts, all fields)": LabelFile("test", "ground_truth.csv",
                                                    ("industry", "employee_band", "business_model", "ats", "tier")),
    "ATS slice (30 accounts, ATS only)": LabelFile("ats_slice", "ats_slice.csv", ("ats",)),
}

OPTIONS = {   # exactly the rubric's values (the same enums the pipeline and eval use), plus unsure
    "industry": [e.value for e in Industry],
    "employee_band": [e.value for e in EmployeeBand],
    "business_model": [e.value for e in BusinessModel],
    "ats": [e.value for e in Ats],
    "tier": [e.value for e in Tier],
}


def choices(field: str) -> list[str]:
    return [NOT_SET, *OPTIONS[field], UNSURE]


# --- reading and writing ----------------------------------------------------------------

def load(lf: LabelFile) -> tuple[list[str], list[dict]]:
    path = label_dir() / lf.filename
    with path.open(newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        return list(reader.fieldnames or []), [dict(r) for r in reader]


def save(lf: LabelFile, columns: list[str], rows: list[dict]) -> None:
    """Write the whole file to a temp file, then swap it in. A crash mid-write can't leave
    a half-written CSV, and the column order is kept exactly as it was."""
    path = label_dir() / lf.filename
    tmp = path.with_suffix(".csv.tmp")
    with tmp.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    os.replace(tmp, path)   # PermissionError if Excel has the file open; the UI reports it


def update_row(lf: LabelFile, columns: list[str], rows: list[dict], index: int, values: dict) -> list[dict]:
    """Apply one row's answers and save immediately, so stopping at any point loses nothing.
    Only the label columns and notes can change; the domain never does."""
    for field, value in values.items():
        if field not in (*lf.fields, "notes"):
            raise ValueError(f"{field} is not editable in {lf.filename}")
        if field != "notes" and value not in choices(field):
            raise ValueError(f"{value!r} is not an allowed {field}")
    rows = [dict(r) for r in rows]
    rows[index].update(values)
    save(lf, columns, rows)
    return rows


# --- progress -----------------------------------------------------------------------------

def is_done(lf: LabelFile, row: dict) -> bool:
    """A row counts as labeled when every field has a value or 'unsure'."""
    return all((row.get(f) or "").strip() for f in lf.fields)


def progress(lf: LabelFile, rows: list[dict]) -> tuple[int, int]:
    return sum(is_done(lf, r) for r in rows), len(rows)


def first_unlabeled(lf: LabelFile, rows: list[dict]) -> int | None:
    return next((i for i, r in enumerate(rows) if not is_done(lf, r)), None)


# --- helpers for the page -------------------------------------------------------------

def guess_name(domain: str) -> str:
    """Search term from the domain: 'agendapro.com' -> 'agendapro'. The label files carry
    no company names, deliberately, so nothing but the domain is shown."""
    return domain.split(".")[0]


def links(domain: str) -> dict[str, str]:
    name = guess_name(domain)
    return {
        "Homepage": f"https://{domain}",
        "Careers page": f"https://{domain}/careers",
        "LinkedIn company search": f"https://www.linkedin.com/search/results/companies/?keywords={quote_plus(name)}",
        "Google: careers": f"https://www.google.com/search?q={quote_plus(name + ' careers')}",
    }


def rubric_sections() -> dict[str, str]:
    """The rubric's text for each field, cut from docs/labeling_rubric.md at its '## <field>'
    headings, so the tool always shows the same definitions as the document."""
    text = rubric_path().read_text(encoding="utf-8")
    parts = re.split(r"^## ", text, flags=re.MULTILINE)
    sections = {}
    for part in parts[1:]:
        heading, _, body = part.partition("\n")
        key = heading.split()[0].rstrip(":")
        sections[key] = f"**{heading.strip()}**\n{body.strip()}"
        if heading.startswith("Rules for the labeler"):
            sections["rules"] = body.strip()
    return sections
