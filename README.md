# signal-scorer

Open-source, signal-based account scoring and enrichment (a "mini-Clay").
Work in progress; the full README (architecture, scoring, eval results, cost) lands in Phase 6.

```bash
pip install uv
uv sync
uv run signal-scorer run            # data/sample_accounts.csv by default
uv run signal-scorer status
uv run signal-scorer retry-failed
uv run pytest
```

Labeling and the dev/test split: see [docs/labeling_rubric.md](docs/labeling_rubric.md).
