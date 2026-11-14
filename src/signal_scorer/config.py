"""Settings loaded from config/settings.yaml."""
import os
from pathlib import Path

import yaml
from dotenv import dotenv_values
from pydantic import BaseModel

ROOT = Path(__file__).resolve().parents[2]


class HttpSettings(BaseModel):
    user_agent: str
    robots_token: str
    timeout_seconds: float = 15
    max_concurrency: int = 8
    per_host_interval_seconds: float = 1.0
    max_retries: int = 3
    retry_backoff_seconds: float = 1.0
    cache_ttl_hours: float = 168
    max_body_chars: int = 20_000_000


class Price(BaseModel):
    input: float   # US$ per million tokens
    output: float


class LlmSettings(BaseModel):
    model: str = "claude-opus-5-5"
    effort: str = "low"
    max_tokens: int = 4000
    max_concurrency: int = 4
    max_input_chars: int = 40_000
    prices: dict[str, Price] = {}

    def price_for(self, model: str) -> Price:
        """Unknown model (e.g. a refusal fallback) -> assume the priciest, never undercount."""
        if model in self.prices:
            return self.prices[model]
        return max(self.prices.values(), key=lambda p: p.output, default=Price(input=10, output=50))


class Settings(BaseModel):
    http: HttpSettings
    llm: LlmSettings = LlmSettings()
    max_spend_usd: float = 2.0
    review_threshold: float = 0.7
    db_path: str = "data/signal_scorer.db"

    def db_file(self) -> Path:
        """SIGNAL_SCORER_DB points a command at another database, e.g. a scratch copy
        for trying review commands without touching the real one."""
        return Path(os.environ.get("SIGNAL_SCORER_DB") or ROOT / self.db_path)


def secret(name: str) -> str | None:
    """Secrets come only from .env (or the real environment), never from settings.yaml.

    Reads .env as utf-8-sig: Notepad and PowerShell often save a BOM, which would
    otherwise glue an invisible character onto the first key's name. A non-empty
    environment variable wins over .env.
    """
    from_file = dotenv_values(ROOT / ".env", encoding="utf-8-sig") if (ROOT / ".env").exists() else {}
    value = os.environ.get(name) or from_file.get(name) or ""
    return value.strip() or None


def load_settings(path: Path | None = None) -> Settings:
    """Validate the YAML up front so a typo fails at startup, not halfway through a run."""
    path = path or ROOT / "config" / "settings.yaml"
    return Settings(**yaml.safe_load(path.read_text(encoding="utf-8")))
