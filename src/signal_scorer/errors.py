"""Exceptions that tell the pipeline how to record a stage outcome.

Anything a stage raises is logged as 'failed'. StageSkipped (and its subclasses) are logged
as 'skipped' instead: we chose not to do the work (robots.txt said no, the budget ran out),
which is different from trying and breaking.
"""


class StageError(Exception):
    """A stage ran but couldn't produce a result (e.g. homepage returned HTTP 404)."""


class StageSkipped(Exception):
    """A stage deliberately didn't run."""


class RobotsDisallowed(StageSkipped):
    def __init__(self, url: str):
        super().__init__(f"robots.txt disallows {url}")


class BudgetExceeded(StageSkipped):
    def __init__(self, max_usd: float, spent: float):
        super().__init__(f"max_spend_usd ${max_usd:.2f} reached (spent ${spent:.4f})")


class RetryableStatus(Exception):
    """HTTP 429 or 5xx: the server may recover, so tenacity should try again."""

    def __init__(self, status: int, url: str):
        self.status = status
        super().__init__(f"HTTP {status} from {url}")
