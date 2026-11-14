"""The labeling tool: blindness, saving after every change, navigation, and the page itself.
Uses scratch label files only; the real ones in data/labels are never touched."""
import ast
import csv
import subprocess
import sys
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from signal_scorer import labeling as L
from signal_scorer.models import Ats, BusinessModel, EmployeeBand, Industry, Tier

ROOT = Path(__file__).resolve().parents[1]
LABEL_CODE = [ROOT / "src" / "signal_scorer" / "labeling.py", ROOT / "app" / "label_app.py"]
RESULT_MODULES = {"db", "pipeline", "hubspot", "evaluate", "research", "enrich", "scoring", "review",
                  "http", "hiring", "homepage", "techstack", "heldout", "cli", "budget"}


# --- blindness ----------------------------------------------------------------------------

def imported_names(path: Path) -> set[str]:
    names = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            base = ("." * node.level) + (node.module or "")
            names |= {f"{base}.{a.name}" if base.endswith(("signal_scorer", ".")) or node.level else base
                      for a in node.names} | {base}
    return names


@pytest.mark.parametrize("path", LABEL_CODE, ids=lambda p: p.name)
def test_label_code_imports_no_pipeline_result_code(path):
    for name in imported_names(path):
        last = name.rstrip(".").split(".")[-1]
        assert last not in RESULT_MODULES, f"{path.name} imports {name}"
        assert name.split(".")[0] not in {"sqlite3", "httpx", "anthropic", "dotenv"}, f"{path.name} imports {name}"


def test_importing_the_label_module_loads_no_pipeline_code_at_all():
    """Checks everything loaded indirectly too, in a clean interpreter."""
    code = ("import sys, signal_scorer.labeling; "
            "print(sorted(m for m in sys.modules if m.startswith('signal_scorer') or m in "
            "('sqlite3', 'httpx', 'anthropic', 'protego')))")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout
    assert eval(out) == ["signal_scorer", "signal_scorer.labeling", "signal_scorer.models"]


@pytest.mark.parametrize("path", LABEL_CODE, ids=lambda p: p.name)
def test_label_code_names_no_result_paths(path):
    """No string in the code (docstrings aside) points at out/, a database, or HubSpot."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    docstrings = {id(n.body[0].value) for n in ast.walk(tree)
                  if isinstance(n, (ast.Module, ast.FunctionDef, ast.ClassDef)) and n.body
                  and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            s = node.value.lower()
            banned = ("out/", "out\\", ".db", "signal_scorer_db", "hubapi", "hubspot", "scored_accounts",
                      "eval_report", "review_queue", "hubspot_payload", "enriched")
            assert not any(bad in s for bad in banned), (path.name, node.value)


# --- choices are exactly the rubric's values ----------------------------------------------

@pytest.mark.parametrize("field, enum", [("industry", Industry), ("employee_band", EmployeeBand),
                                         ("business_model", BusinessModel), ("ats", Ats), ("tier", Tier)])
def test_dropdowns_offer_exactly_the_rubric_values_plus_unsure(field, enum):
    assert L.choices(field) == ["", *[e.value for e in enum], "unsure"]


def test_rubric_text_found_for_every_field():
    sections = L.rubric_sections()
    for field in ("industry", "employee_band", "business_model", "ats", "tier", "rules"):
        assert sections.get(field), field
    assert "sales_marketing" in sections["industry"]


# --- saving and progress, on scratch files ------------------------------------------------

@pytest.fixture
def labels(tmp_path, monkeypatch):
    monkeypatch.setenv("SIGNAL_SCORER_LABEL_DIR", str(tmp_path))
    (tmp_path / "ground_truth.csv").write_text(
        "domain,industry,employee_band,business_model,ats,tier,notes\n"
        "alpha-test.com,,,,,,\nbeta-test.com,,,,,,\ngamma-test.com,,,,,,\n", encoding="utf-8")
    (tmp_path / "ats_slice.csv").write_text("domain,ats,notes\nslice-one.com,,\nslice-two.com,,\n", encoding="utf-8")
    return tmp_path


TEST = L.FILES["Test set (84 accounts, all fields)"]
SLICE = L.FILES["ATS slice (30 accounts, ATS only)"]


def read(path):
    with path.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def test_each_change_is_written_to_disk_immediately(labels):
    cols, rows = L.load(TEST)
    L.update_row(TEST, cols, rows, 1, {"industry": "fintech", "notes": "checked homepage"})
    on_disk = read(labels / "ground_truth.csv")
    assert on_disk[1]["industry"] == "fintech" and on_disk[1]["notes"] == "checked homepage"
    assert [r["domain"] for r in on_disk] == ["alpha-test.com", "beta-test.com", "gamma-test.com"]
    assert list(on_disk[0]) == cols  # column order kept
    assert not (labels / "ground_truth.csv.tmp").exists()


@pytest.mark.parametrize("values", [{"industry": "Fintech"}, {"industry": "devtools"}, {"domain": "evil.com"},
                                    {"employee_band": "10-Jan"}])
def test_only_allowed_values_can_be_saved(labels, values):
    cols, rows = L.load(TEST)
    with pytest.raises(ValueError):
        L.update_row(TEST, cols, rows, 0, values)


def test_unsure_counts_as_labeled_and_progress_moves(labels):
    cols, rows = L.load(TEST)
    assert L.progress(TEST, rows) == (0, 3) and L.first_unlabeled(TEST, rows) == 0
    rows = L.update_row(TEST, cols, rows, 0, {"industry": "fintech", "employee_band": "unsure",
                                              "business_model": "B2B", "ats": "lever", "tier": "unsure"})
    assert L.progress(TEST, rows) == (1, 3) and L.first_unlabeled(TEST, rows) == 1


def test_ats_slice_needs_only_ats(labels):
    cols, rows = L.load(SLICE)
    rows = L.update_row(SLICE, cols, rows, 0, {"ats": "ashby"})
    assert L.progress(SLICE, rows) == (1, 2)


def test_links():
    assert L.links("agendapro.com") == {
        "Homepage": "https://agendapro.com",
        "Careers page": "https://agendapro.com/careers",
        "LinkedIn company search": "https://www.linkedin.com/search/results/companies/?keywords=agendapro",
        "Google: careers": "https://www.google.com/search?q=agendapro+careers",
    }


# --- the page, driven headlessly ----------------------------------------------------------

def app():
    return AppTest.from_file(str(ROOT / "app" / "label_app.py"), default_timeout=30).run()


def test_page_shows_one_domain_with_progress(labels):
    at = app()
    assert not at.exception
    assert at.header[0].value == "alpha-test.com"
    assert "0/3 labeled" in at.get("progress")[0].proto.text
    assert [s.label for s in at.selectbox][1:] == ["industry", "employee_band", "business_model", "ats", "tier"]


def test_page_saves_on_change_and_navigates(labels):
    at = app()
    at.selectbox(key="test:alpha-test.com:industry").set_value("security").run()
    assert read(labels / "ground_truth.csv")[0]["industry"] == "security"   # saved, no button needed
    at.button(key="next").click().run()
    assert at.header[0].value == "beta-test.com"
    at.button(key="back").click().run()
    assert at.header[0].value == "alpha-test.com"
    assert at.selectbox(key="test:alpha-test.com:industry").value == "security"


def test_jump_to_first_unlabeled(labels):
    cols, rows = L.load(TEST)
    L.update_row(TEST, cols, rows, 0, {f: "unsure" for f in TEST.fields})
    at = app()
    assert at.header[0].value == "beta-test.com"           # opens at the first unlabeled row
    at.button(key="next").click().run()
    at.button(key="jump").click().run()
    assert at.header[0].value == "beta-test.com"


def test_switching_to_the_ats_slice(labels):
    at = app()
    at.selectbox(key="file").set_value("ATS slice (30 accounts, ATS only)").run()
    assert at.header[0].value == "slice-one.com"
    assert [s.label for s in at.selectbox][1:] == ["ats"]
