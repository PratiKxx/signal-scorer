import pytest

from signal_scorer import db
from signal_scorer.config import ROOT, HttpSettings, Settings, load_settings


@pytest.fixture(autouse=True)
def no_real_api_key(monkeypatch):
    """Tests must never create a real Anthropic client, even if .env has a key."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")


@pytest.fixture
def conn():
    return db.connect(":memory:")


@pytest.fixture
def settings():
    """Real settings shape, but no waiting: tests must be fast and never sleep for backoff."""
    return Settings(
        http=HttpSettings(user_agent="signal-scorer-test/0", robots_token="signal-scorer",
                          per_host_interval_seconds=0, retry_backoff_seconds=0, max_retries=3),
        llm=load_settings(ROOT / "config" / "settings.yaml").llm,  # real model + price table
        max_spend_usd=1.0,
    )
