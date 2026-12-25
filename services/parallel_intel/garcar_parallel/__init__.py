"""Garcar Parallel Intelligence: one guarded client for every Parallel API.

Search, Extract, Responses, Task, Decisions and Monitor behind a single
cost-guarded client, a FastAPI router, agent tool adapters and a CLI.
"""
from .budget import BudgetExceeded, DailyBudget, get_budget
from .client import (
    CostGuardError,
    NotConfigured,
    ParallelIntel,
    TaskPending,
    get_intel,
)
from .config import Settings, load_settings

__all__ = [
    "BudgetExceeded",
    "CostGuardError",
    "DailyBudget",
    "NotConfigured",
    "ParallelIntel",
    "Settings",
    "TaskPending",
    "get_budget",
    "get_intel",
    "load_settings",
]
__version__ = "0.1.0"
