"""Settings loaded from config/settings.yaml."""
from pathlib import Path

import yaml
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


class Settings(BaseModel):
    http: HttpSettings
    max_spend_usd: float = 2.0
    db_path: str = "data/signal_scorer.db"

    def db_file(self) -> Path:
        return ROOT / self.db_path


def load_settings(path: Path | None = None) -> Settings:
    """Validate the YAML up front so a typo fails at startup, not halfway through a run."""
    path = path or ROOT / "config" / "settings.yaml"
    return Settings(**yaml.safe_load(path.read_text(encoding="utf-8")))
