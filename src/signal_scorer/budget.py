"""Spend cap for paid API calls (the LLM step from Phase 3)."""
from .errors import BudgetExceeded


class Budget:
    """Reserve-then-settle, so concurrent calls can't jointly overshoot the cap.

    If we only compared `spent` to the cap, eight calls running at once could each see
    $1.99 spent and all go ahead. Instead each call first reserves its worst-case cost
    (max tokens x price); the reservation fails if spent + other reservations + this one
    would pass the cap. After the call, the reservation is swapped for the real cost.
    """

    def __init__(self, max_usd: float):
        self.max_usd = max_usd
        self.spent = 0.0
        self.reserved = 0.0
        self.stopped = False  # once True, the pipeline skips every remaining stage

    def reserve(self, estimate_usd: float) -> None:
        if self.stopped or self.spent + self.reserved + estimate_usd > self.max_usd:
            self.stopped = True
            raise BudgetExceeded(self.max_usd, self.spent)
        self.reserved += estimate_usd

    def settle(self, estimate_usd: float, actual_usd: float) -> None:
        self.reserved -= estimate_usd
        self.spent += actual_usd

    def stop_reason(self) -> str:
        return f"max_spend_usd ${self.max_usd:.2f} reached (spent ${self.spent:.4f})"
