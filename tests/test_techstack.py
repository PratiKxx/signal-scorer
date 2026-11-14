"""Tech detection on real homepages recorded from dev-set companies. Expected tools were
checked by hand against each evidence snippet."""
import gzip
from pathlib import Path

import pytest

from signal_scorer.techstack import detect_tools

FIX = Path(__file__).parent / "fixtures"


def names(fixture: str) -> set[str]:
    html = gzip.decompress((FIX / fixture).read_bytes()).decode("utf-8")
    return {t["name"] for t in detect_tools(html)}


def test_netlify_hubspot():
    assert {"HubSpot", "Google Tag Manager", "Google Ads", "OneTrust"} <= names("home_netlify.html.gz")


def test_circleci_abm_stack():
    found = names("home_circleci.html.gz")
    assert {"Marketo", "Segment", "6sense", "ZoomInfo", "LinkedIn Insight Tag"} <= found
    assert "HubSpot" not in found


def test_fivetran_webflow_site():
    assert names("home_fivetran.html.gz") == {"Google Tag Manager", "Optimizely", "Webflow"}


def test_evidence_is_the_matched_snippet():
    tools = detect_tools('<script async src="//js.hs-scripts.com/7477936.js"></script>')
    assert tools == [{"name": "HubSpot", "category": "marketing_automation",
                      "evidence": '<script async src="//js.hs-scripts.com/7477936.js"></script>'}]


@pytest.mark.parametrize("html", [
    '<div class="gtm-banner">',                     # CSS class, not Google Tag Manager
    "We integrate with HubSpot and Marketo.",       # marketing copy, not an installed tool
    "<p>Segment your audience</p>",
])
def test_no_false_positives_from_page_copy(html):
    assert detect_tools(html) == []
