"""Parallel web research tools for the agent fabric (read-only; no send/charge/dial).

    from agents.web_research import register_web_research_tools
    register_web_research_tools(engine)   # adds search_web, read_pages, web_answer

Each call is budget-capped by PARALLEL_DAILY_BUDGET_USD. Returned page text is
untrusted evidence and is labelled as such for the calling agent.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

try:
    import garcar_parallel  # noqa: F401
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services" / "parallel_intel"))

from garcar_parallel.tools import anthropic_tools, engine_adapters, openai_tools, run_tool  # noqa: E402

__all__ = ["anthropic_tools", "openai_tools", "register_web_research_tools", "run_tool"]


def register_web_research_tools(engine: Any) -> list[str]:
    """Register on any object exposing register_tool(name, fn), e.g. AgentEngine."""
    adapters = engine_adapters()
    for name, fn in adapters.items():
        engine.register_tool(name, fn)
    return sorted(adapters)
