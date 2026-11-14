"""Guards for the eval design: the dev/test split stays separate, the label template stays
blind, and the rubric uses exactly the enum values the code uses."""
import csv
import re

from signal_scorer.config import ROOT
from signal_scorer.ingest import normalize_domain
from signal_scorer.models import Ats, BusinessModel, EmployeeBand, Industry, Tier

DEV = ROOT / "data" / "sample_accounts.csv"
TEST = ROOT / "data" / "labels" / "ground_truth.csv"
RUBRIC = ROOT / "docs" / "labeling_rubric.md"
LABEL_COLUMNS = ["domain", "industry", "employee_band", "business_model", "ats", "tier", "notes"]


def rows(path):
    with path.open(newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def test_dev_and_test_sets_do_not_overlap():
    dev = {normalize_domain(r["domain"]) for r in rows(DEV)}
    test = {normalize_domain(r["domain"]) for r in rows(TEST)}
    assert len(dev) == 30
    assert not dev & test, f"dev domains leaked into the test set: {dev & test}"


def test_label_template_has_only_domain_and_label_columns():
    with TEST.open(newline="", encoding="utf-8-sig") as f:
        assert next(csv.reader(f)) == LABEL_COLUMNS


def test_label_values_are_blank_or_on_the_fixed_lists():
    """Before labeling everything is blank; after, every value must be on the list.
    This catches Excel turning 1-10 into 10-Jan."""
    allowed = {
        "industry": {e.value for e in Industry},
        "employee_band": {e.value for e in EmployeeBand},
        "business_model": {e.value for e in BusinessModel},
        "ats": {e.value for e in Ats},
        "tier": {e.value for e in Tier},
    }
    for row in rows(TEST):
        for column, values in allowed.items():
            assert row[column].strip() in values | {"", "unsure"}, f"{row['domain']}: bad {column} {row[column]!r}"


def test_rubric_lists_exactly_the_code_enums():
    text = RUBRIC.read_text(encoding="utf-8")
    industry_section = text.split("## industry")[1].split("## employee_band")[0]
    rubric_industries = set(re.findall(r"^\| `([a-z_]+)` \|", industry_section, re.MULTILINE))
    assert rubric_industries == {e.value for e in Industry}
    assert len(rubric_industries) == 15
    for enum in (EmployeeBand, BusinessModel, Ats, Tier):
        for e in enum:
            assert f"`{e.value}`" in text, f"{e.value} missing from rubric"
