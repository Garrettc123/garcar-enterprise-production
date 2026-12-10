"""Runtime settings, read from the environment. Secrets are never logged."""
from __future__ import annotations

import os
from dataclasses import dataclass, field

SEARCH_MODES = ("turbo", "fast", "basic", "advanced")
RESPONSE_EFFORTS = ("low", "medium", "high")
MONITOR_PROCESSORS = ("lite", "base")
# Ordered cheapest to most expensive. "-fast" variants share their base tier's price rank.
TASK_PROCESSORS = ("lite", "base", "core", "core2x", "pro", "ultra", "ultra2x", "ultra4x", "ultra8x")


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    api_key: str | None = field(default=None, repr=False)
    webhook_secret: str | None = field(default=None, repr=False)
    base_url: str | None = None
    # Public HTTPS URL of POST /api/research/webhooks/parallel, used for Task and Monitor callbacks.
    webhook_url: str | None = None
    search_mode: str = "fast"
    response_effort: str = "low"
    task_processor: str = "base"
    max_task_processor: str = "base"
    monitor_processor: str = "lite"
    monitor_frequency: str = "1d"
    daily_budget_usd: float = 5.00
    budget_file: str | None = None
    auto_enrich_leads: bool = True
    request_timeout_s: float = 60.0

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    def public(self) -> dict:
        """Safe-to-return view: no key, no secret."""
        return {
            "configured": self.configured,
            "webhook_secret_set": bool(self.webhook_secret),
            "webhook_url": self.webhook_url,
            "search_mode": self.search_mode,
            "response_effort": self.response_effort,
            "task_processor": self.task_processor,
            "max_task_processor": self.max_task_processor,
            "monitor_processor": self.monitor_processor,
            "monitor_frequency": self.monitor_frequency,
            "daily_budget_usd": self.daily_budget_usd,
            "auto_enrich_leads": self.auto_enrich_leads,
        }


def load_settings() -> Settings:
    return Settings(
        api_key=os.getenv("PARALLEL_API_KEY") or None,
        webhook_secret=os.getenv("PARALLEL_WEBHOOK_SECRET") or None,
        base_url=os.getenv("PARALLEL_BASE_URL") or None,
        webhook_url=os.getenv("PARALLEL_WEBHOOK_URL") or None,
        search_mode=os.getenv("PARALLEL_SEARCH_MODE", "fast"),
        response_effort=os.getenv("PARALLEL_RESPONSE_EFFORT", "low"),
        task_processor=os.getenv("PARALLEL_TASK_PROCESSOR", "base"),
        max_task_processor=os.getenv("PARALLEL_MAX_TASK_PROCESSOR", "base"),
        monitor_processor=os.getenv("PARALLEL_MONITOR_PROCESSOR", "lite"),
        monitor_frequency=os.getenv("PARALLEL_MONITOR_FREQUENCY", "1d"),
        daily_budget_usd=_env_float("PARALLEL_DAILY_BUDGET_USD", 5.00),
        budget_file=os.getenv("PARALLEL_BUDGET_FILE") or None,
        auto_enrich_leads=_env_bool("PARALLEL_AUTO_ENRICH_LEADS", True),
        request_timeout_s=_env_float("PARALLEL_TIMEOUT_S", 60.0),
    )
