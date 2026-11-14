import pytest

from signal_scorer.ingest import normalize_domain, read_accounts


@pytest.mark.parametrize("raw, expected", [
    ("stripe.com", "stripe.com"),
    ("https://www.Stripe.com/pricing?x=1", "stripe.com"),
    ("http://stripe.com:8080/", "stripe.com"),
    ("  WWW.STRIPE.COM  ", "stripe.com"),
    ("stripe.com.", "stripe.com"),
    ("jane@stripe.com", "stripe.com"),
    ("https://user:pw@stripe.com", "stripe.com"),
    ("app.stripe.com", "app.stripe.com"),      # non-www subdomains are kept on purpose
    ("bbc.co.uk", "bbc.co.uk"),
    ("cribl.io/careers", "cribl.io"),
])
def test_normalize_domain(raw, expected):
    assert normalize_domain(raw) == expected


@pytest.mark.parametrize("raw", ["", None, "   ", "not a domain", "localhost", "http://", "exa mple.com", "https://[::1"])
def test_normalize_domain_rejects_garbage(raw):
    assert normalize_domain(raw) is None


def test_read_accounts_dedupes_and_reports_rejects(tmp_path):
    csv_file = tmp_path / "accounts.csv"
    csv_file.write_text(
        "﻿Domain,Company_Name\n"          # Excel BOM + odd header casing
        "https://www.gong.io/,Gong\n"
        "gong.io,Gong duplicate\n"
        "not a domain,Broken\n"
        "cribl.io,\n",
        encoding="utf-8",
    )
    accounts, rejects = read_accounts(csv_file)
    assert [(a.domain, a.company_name) for a in accounts] == [("gong.io", "Gong"), ("cribl.io", None)]
    assert rejects == [(3, "gong.io", "duplicate of gong.io"), (4, "not a domain", "not a valid domain")]


def test_read_accounts_requires_domain_column(tmp_path):
    csv_file = tmp_path / "bad.csv"
    csv_file.write_text("website\nstripe.com\n", encoding="utf-8")
    with pytest.raises(ValueError, match="domain"):
        read_accounts(csv_file)
