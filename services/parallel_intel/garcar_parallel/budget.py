"""Price list and a daily spend cap, so no loop can quietly drain the Parallel balance.

Prices are list prices in USD per call from https://docs.parallel.ai/getting-started/pricing
(checked 2026-12-09). Spend is an estimate charged before each call; Parallel's
platform dashboard remains the billing source of truth.
"""
from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path

SEARCH_COST = {"turbo": 0.001, "fast": 0.001, "basic": 0.005, "advanced": 0.005}
SEARCH_EXTRA_RESULT_COST = 0.001  # each result beyond the first 10
EXTRACT_COST_PER_URL = 0.001
DECISION_COST = 0.001
RESPONSE_COST = {"low": 0.01, "medium": 0.05, "high": 0.25}
TASK_COST = {
    "lite": 0.005, "base": 0.01, "core": 0.025, "core2x": 0.05, "pro": 0.10,
    "ultra": 0.30, "ultra2x": 0.60, "ultra4x": 1.20, "ultra8x": 2.40,
}
MONITOR_COST_PER_RUN = {"lite": 0.003, "base": 0.01}


def task_tier(processor: str) -> str:
    """'base-fast' -> 'base'. Fast variants are billed at their tier's rate."""
    return processor.removesuffix("-fast")


def search_cost(mode: str, max_results: int | None = None) -> float:
    extra = max(0, (max_results or 10) - 10)
    return SEARCH_COST[mode] + extra * SEARCH_EXTRA_RESULT_COST


class BudgetExceeded(RuntimeError):
    """Raised before a call that would push today's estimated spend over the cap."""


class DailyBudget:
    """Thread-safe UTC-day spend ledger, optionally persisted to a JSON file."""

    def __init__(self, cap_usd: float, path: str | None = None):
        self.cap_usd = float(cap_usd)
        self._path = Path(path) if path else None
        self._lock = threading.Lock()
        self._day = self._today()
        self._spent = 0.0
        self._calls: dict[str, int] = {}
        self._load()

    @staticmethod
    def _today() -> str:
        return datetime.now(timezone.utc).date().isoformat()

    def _load(self) -> None:
        if not self._path or not self._path.exists():
            return
        try:
            data = json.loads(self._path.read_text())
        except (OSError, ValueError):
            return
        if data.get("day") == self._day:
            self._spent = float(data.get("spent_usd", 0.0))
            self._calls = {k: int(v) for k, v in data.get("calls", {}).items()}

    def _save(self) -> None:
        if not self._path:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"day": self._day, "spent_usd": round(self._spent, 6), "calls": self._calls}))
        tmp.replace(self._path)

    def _roll(self) -> None:
        today = self._today()
        if today != self._day:
            self._day, self._spent, self._calls = today, 0.0, {}

    def charge(self, kind: str, cost_usd: float) -> None:
        with self._lock:
            self._roll()
            if self._spent + cost_usd > self.cap_usd + 1e-9:
                raise BudgetExceeded(
                    f"Daily Parallel budget reached: ${self._spent:.3f} of ${self.cap_usd:.2f} spent today; "
                    f"{kind} needs ${cost_usd:.3f}. Raise PARALLEL_DAILY_BUDGET_USD to allow more."
                )
            self._spent += cost_usd
            self._calls[kind] = self._calls.get(kind, 0) + 1
            self._save()

    def refund(self, kind: str, cost_usd: float) -> None:
        """Undo a charge for a call that failed before Parallel accepted it."""
        with self._lock:
            self._roll()
            self._spent = max(0.0, self._spent - cost_usd)
            if self._calls.get(kind):
                self._calls[kind] -= 1
            self._save()

    def snapshot(self) -> dict:
        with self._lock:
            self._roll()
            return {
                "day_utc": self._day,
                "cap_usd": self.cap_usd,
                "spent_usd_estimate": round(self._spent, 4),
                "remaining_usd_estimate": round(max(0.0, self.cap_usd - self._spent), 4),
                "calls": dict(self._calls),
            }


_budget: DailyBudget | None = None
_budget_lock = threading.Lock()


def get_budget() -> DailyBudget:
    global _budget
    with _budget_lock:
        if _budget is None:
            from .config import load_settings
            s = load_settings()
            _budget = DailyBudget(s.daily_budget_usd, s.budget_file)
        return _budget
