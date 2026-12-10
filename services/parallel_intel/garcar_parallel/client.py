"""One guarded client for all six Parallel APIs.

Every call: validates input, checks the processor/effort against the cost ceiling,
charges the daily budget estimate, calls the official ``parallel-web`` SDK, and
returns plain JSON-safe dicts. Web content in results is untrusted data.
"""
from __future__ import annotations

import logging
import threading
from typing import Any, Iterable

from . import budget as pricing
from .budget import DailyBudget, get_budget
from .config import (
    MONITOR_PROCESSORS,
    RESPONSE_EFFORTS,
    SEARCH_MODES,
    TASK_PROCESSORS,
    Settings,
    load_settings,
)

logger = logging.getLogger("garcar.parallel")

MAX_EXTRACT_URLS = 20
MAX_SEARCH_QUERIES = 5
MAX_DECISION_QUESTIONS = 100


class NotConfigured(RuntimeError):
    """PARALLEL_API_KEY is not set in this process."""


class CostGuardError(ValueError):
    """A requested tier is above the configured ceiling."""


class TaskPending(RuntimeError):
    """A blocking result wait ended before the run finished (HTTP 408). Poll again."""

    def __init__(self, run_id: str):
        super().__init__(f"Task run {run_id} is still running; poll again or wait for the webhook.")
        self.run_id = run_id


def _dump(obj: Any) -> Any:
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    if hasattr(obj, "model_dump"):
        return obj.model_dump(mode="json")
    if isinstance(obj, dict):
        return {k: _dump(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_dump(v) for v in obj]
    return obj


def _clean_list(values: Iterable[str] | None, *, name: str, max_items: int, required: bool) -> list[str]:
    items = [v.strip() for v in (values or []) if isinstance(v, str) and v.strip()]
    if required and not items:
        raise ValueError(f"{name} needs at least one non-empty entry")
    if len(items) > max_items:
        raise ValueError(f"{name} accepts at most {max_items} entries, got {len(items)}")
    return items


def _status_code(exc: Exception) -> int | None:
    return getattr(exc, "status_code", None)


class ParallelIntel:
    """Facade over the Parallel SDK with Garcar's cost and safety rules applied."""

    def __init__(self, settings: Settings | None = None, *, sdk: Any = None, budget: DailyBudget | None = None):
        self.settings = settings or load_settings()
        self._sdk = sdk
        self._sdk_lock = threading.Lock()
        self.budget = budget or get_budget()

    # ------------------------------------------------------------------ plumbing
    @property
    def sdk(self):
        if self._sdk is None:
            if not self.settings.configured:
                raise NotConfigured(
                    "PARALLEL_API_KEY is not set. Create a key at https://platform.parallel.ai "
                    "and add it to this service's environment."
                )
            with self._sdk_lock:
                if self._sdk is None:
                    from parallel import Parallel  # imported lazily so tests and CI run without it

                    kwargs: dict[str, Any] = {
                        "api_key": self.settings.api_key,
                        "max_retries": 3,  # SDK retries 408/429/5xx with backoff
                        "timeout": self.settings.request_timeout_s,
                    }
                    if self.settings.base_url:
                        kwargs["base_url"] = self.settings.base_url
                    self._sdk = Parallel(**kwargs)
        return self._sdk

    def _call(self, kind: str, cost: float, fn, *args, **kwargs):
        self.budget.charge(kind, cost)
        try:
            return fn(*args, **kwargs)
        except Exception as exc:  # refund only when Parallel clearly did not do billable work
            code = _status_code(exc)
            name = type(exc).__name__
            if (code is not None and 400 <= code < 500 and code != 408) or name == "APIConnectionError":
                self.budget.refund(kind, cost)
            raise

    # ------------------------------------------------------------------ Search
    def search(
        self,
        objective: str,
        search_queries: Iterable[str],
        *,
        mode: str | None = None,
        max_results: int | None = None,
        include_domains: Iterable[str] | None = None,
        exclude_domains: Iterable[str] | None = None,
        after_date: str | None = None,
        session_id: str | None = None,
    ) -> dict:
        """Ranked pages with excerpts. ~700 ms and $0.001 in the default ``fast`` mode."""
        mode = mode or self.settings.search_mode
        if mode not in SEARCH_MODES:
            raise ValueError(f"mode must be one of {SEARCH_MODES}")
        objective = (objective or "").strip()
        queries = _clean_list(search_queries, name="search_queries", max_items=MAX_SEARCH_QUERIES, required=True)
        advanced: dict[str, Any] = {}
        if max_results:
            if not 1 <= int(max_results) <= 40:
                raise ValueError("max_results must be between 1 and 40")
            advanced["max_results"] = int(max_results)
        policy: dict[str, Any] = {}
        inc = _clean_list(include_domains, name="include_domains", max_items=50, required=False)
        exc = _clean_list(exclude_domains, name="exclude_domains", max_items=50, required=False)
        if inc:
            policy["include_domains"] = inc
        if exc:
            policy["exclude_domains"] = exc
        if after_date:
            policy["after_date"] = after_date
        if policy:
            advanced["source_policy"] = policy
        kwargs: dict[str, Any] = {"search_queries": queries, "mode": mode}
        if objective:
            kwargs["objective"] = objective
        if advanced:
            kwargs["advanced_settings"] = advanced
        if session_id:
            kwargs["session_id"] = session_id
        raw = _dump(self._call("search", pricing.search_cost(mode, max_results), self.sdk.search, **kwargs))
        return {
            "search_id": raw.get("search_id"),
            "session_id": raw.get("session_id"),
            "mode": mode,
            "results": [
                {
                    "url": r.get("url"),
                    "title": r.get("title"),
                    "publish_date": r.get("publish_date"),
                    "excerpts": r.get("excerpts") or [],
                }
                for r in raw.get("results") or []
            ],
            "warnings": raw.get("warnings"),
        }

    # ------------------------------------------------------------------ Extract
    def extract(
        self,
        urls: Iterable[str],
        objective: str | None = None,
        *,
        full_content: bool = False,
        session_id: str | None = None,
    ) -> dict:
        """Clean markdown from known URLs (PDFs and JS pages included). $0.001 per URL."""
        clean = _clean_list(urls, name="urls", max_items=MAX_EXTRACT_URLS, required=True)
        bad = [u for u in clean if not u.lower().startswith(("http://", "https://"))]
        if bad:
            raise ValueError(f"urls must be http(s): {bad[:3]}")
        kwargs: dict[str, Any] = {"urls": clean}
        if objective:
            kwargs["objective"] = objective
        if full_content:
            kwargs["advanced_settings"] = {"full_content": True}
        if session_id:
            kwargs["session_id"] = session_id
        raw = _dump(self._call("extract", pricing.EXTRACT_COST_PER_URL * len(clean), self.sdk.extract, **kwargs))
        return {
            "extract_id": raw.get("extract_id"),
            "session_id": raw.get("session_id"),
            "results": [
                {
                    "url": r.get("url"),
                    "title": r.get("title"),
                    "publish_date": r.get("publish_date"),
                    "excerpts": r.get("excerpts") or [],
                    "full_content": r.get("full_content"),
                }
                for r in raw.get("results") or []
            ],
            # Failed URLs are reported only here, never as an HTTP error.
            "errors": raw.get("errors") or [],
            "warnings": raw.get("warnings"),
        }

    def research(self, objective: str, search_queries: Iterable[str], *, read_top: int = 3, mode: str | None = None) -> dict:
        """Search, then Extract the top pages in the same session. Cost ≈ $0.001 + $0.001 × read_top."""
        found = self.search(objective, search_queries, mode=mode)
        top = [r["url"] for r in found["results"][: max(0, min(read_top, MAX_EXTRACT_URLS))] if r.get("url")]
        pages = self.extract(top, objective, session_id=found.get("session_id")) if top else {"results": [], "errors": []}
        return {"objective": objective, "search": found, "pages": pages}

    # ------------------------------------------------------------------ Responses
    def answer(
        self,
        question: str,
        *,
        effort: str | None = None,
        previous_response_id: str | None = None,
        instructions: str | None = None,
    ) -> dict:
        """A cited answer in one synchronous call (OpenAI Responses-compatible)."""
        effort = effort or self.settings.response_effort
        if effort not in RESPONSE_EFFORTS:
            raise ValueError(f"effort must be one of {RESPONSE_EFFORTS}")
        question = (question or "").strip()
        if not question:
            raise ValueError("question is required")
        kwargs: dict[str, Any] = {
            "model": "parallel",
            "input": question,
            "reasoning": {"effort": effort},
            # Responses documents Bearer auth; send it alongside the SDK's x-api-key.
            "extra_headers": {"Authorization": f"Bearer {self.settings.api_key}"},
            "timeout": max(self.settings.request_timeout_s, 120.0),
        }
        if previous_response_id:
            kwargs["previous_response_id"] = previous_response_id
        if instructions:
            kwargs["instructions"] = instructions
        raw = _dump(self._call("responses", pricing.RESPONSE_COST[effort], self.sdk.responses.create, **kwargs))
        texts: list[str] = []
        citations: list[dict] = []
        searches = 0
        for item in raw.get("output") or []:
            if item.get("type") == "web_search_call":
                searches += 1
            if item.get("type") != "message":
                continue
            for part in item.get("content") or []:
                if part.get("type") != "output_text":
                    continue
                texts.append(part.get("text") or "")
                for a in part.get("annotations") or []:
                    if a.get("type") == "url_citation":
                        citations.append(
                            {"url": a.get("url"), "title": a.get("title"),
                             "start_index": a.get("start_index"), "end_index": a.get("end_index")}
                        )
        return {
            "response_id": raw.get("id"),
            "status": raw.get("status"),
            "effort": raw.get("effort_used") or effort,
            "text": "\n".join(t for t in texts if t),
            "citations": citations,
            "web_searches": searches,
            "error": raw.get("error"),
        }

    # ------------------------------------------------------------------ Task
    def _check_task_processor(self, processor: str) -> str:
        tier = pricing.task_tier(processor)
        if tier not in TASK_PROCESSORS:
            raise ValueError(f"unknown processor {processor!r}; use one of {TASK_PROCESSORS}")
        ceiling = pricing.task_tier(self.settings.max_task_processor)
        ceiling = ceiling if ceiling in TASK_PROCESSORS else "base"
        if TASK_PROCESSORS.index(tier) > TASK_PROCESSORS.index(ceiling):
            raise CostGuardError(
                f"processor {processor!r} (${pricing.TASK_COST[tier]:.3f}/run) is above the ceiling "
                f"{ceiling!r} (${pricing.TASK_COST[ceiling]:.3f}/run). Raise PARALLEL_MAX_TASK_PROCESSOR "
                "only after approving the per-run cost."
            )
        return tier

    def create_task(
        self,
        input: str | dict,
        output_schema: str | dict,
        *,
        processor: str | None = None,
        metadata: dict[str, str | float | bool] | None = None,
        webhook: bool = True,
        include_domains: Iterable[str] | None = None,
        previous_interaction_id: str | None = None,
    ) -> dict:
        """Start background research or enrichment. Returns at once with a run_id."""
        processor = processor or self.settings.task_processor
        tier = self._check_task_processor(processor)
        if not input:
            raise ValueError("input is required")
        if isinstance(output_schema, str):
            spec: dict[str, Any] = {"output_schema": output_schema}
        else:
            spec = {"output_schema": output_schema}
        kwargs: dict[str, Any] = {"input": input, "task_spec": spec, "processor": processor}
        if metadata:
            kwargs["metadata"] = metadata
        if webhook and self.settings.webhook_url:
            kwargs["webhook"] = {"url": self.settings.webhook_url, "event_types": ["task_run.status"]}
        inc = _clean_list(include_domains, name="include_domains", max_items=50, required=False)
        if inc:
            kwargs["source_policy"] = {"include_domains": inc}
        if previous_interaction_id:
            kwargs["previous_interaction_id"] = previous_interaction_id
        raw = _dump(self._call("task", pricing.TASK_COST[tier], self.sdk.task_run.create, **kwargs))
        return {
            "run_id": raw.get("run_id"),
            "status": raw.get("status"),
            "processor": raw.get("processor") or processor,
            "interaction_id": raw.get("interaction_id"),
            "webhook": bool(kwargs.get("webhook")),
        }

    def task_result(self, run_id: str, *, wait_seconds: int = 600) -> dict:
        """Block up to wait_seconds for a run's output. Raises TaskPending on 408."""
        try:
            raw = _dump(self.sdk.task_run.result(run_id, api_timeout=int(wait_seconds)))
        except Exception as exc:
            if _status_code(exc) == 408 or type(exc).__name__ == "APITimeoutError":
                raise TaskPending(run_id) from exc
            raise
        run = raw.get("run") or {}
        output = raw.get("output") or {}
        return {
            "run_id": run.get("run_id") or run_id,
            "status": run.get("status"),
            "processor": run.get("processor"),
            "interaction_id": run.get("interaction_id"),
            "output_type": output.get("type"),
            "content": output.get("content"),
            # Per-field citations, reasoning and confidence.
            "basis": output.get("basis") or [],
            "error": run.get("error"),
            "warnings": run.get("warnings"),
        }

    def task_status(self, run_id: str) -> dict:
        raw = _dump(self.sdk.task_run.retrieve(run_id))
        return {k: raw.get(k) for k in ("run_id", "status", "is_active", "processor", "error", "metadata", "created_at", "modified_at")}

    # ------------------------------------------------------------------ Decisions
    def decide(self, state: Any, questions: dict[str, dict]) -> dict:
        """Typed web-grounded answers: noul (probability), choice, or score. $0.001 per request."""
        if not isinstance(questions, dict) or not questions:
            raise ValueError("questions must be a non-empty object keyed by question name")
        if len(questions) > MAX_DECISION_QUESTIONS:
            raise ValueError(f"at most {MAX_DECISION_QUESTIONS} questions per request")
        raw = _dump(self._call("decisions", pricing.DECISION_COST, self.sdk.decisions.create,
                               state=state, questions=questions))
        answers = raw.get("answers") or {}
        return {
            "decision_id": raw.get("decision_id"),
            "answers": answers,
            # A refusal arrives inside a 200; never read it as "false" or "zero".
            "refused": sorted(k for k, v in answers.items() if (v or {}).get("type") == "refusal"),
            "citations": raw.get("citations") or [],
        }

    # ------------------------------------------------------------------ Monitor
    def create_monitor(
        self,
        query: str,
        *,
        frequency: str | None = None,
        processor: str | None = None,
        metadata: dict[str, str] | None = None,
        include_domains: Iterable[str] | None = None,
        location: str | None = None,
    ) -> dict:
        """Start a scheduled web watch. It runs once now and bills every run until cancelled."""
        processor = processor or self.settings.monitor_processor
        if processor not in MONITOR_PROCESSORS:
            raise CostGuardError(f"monitor processor must be one of {MONITOR_PROCESSORS}")
        query = (query or "").strip()
        if not query:
            raise ValueError("query is required")
        settings: dict[str, Any] = {"query": query}
        adv: dict[str, Any] = {}
        inc = _clean_list(include_domains, name="include_domains", max_items=50, required=False)
        if inc:
            adv["source_policy"] = {"include_domains": inc}
        if location:
            adv["location"] = location
        if adv:
            settings["advanced_settings"] = adv
        kwargs: dict[str, Any] = {
            "type": "event_stream",
            "frequency": frequency or self.settings.monitor_frequency,
            "processor": processor,
            "settings": settings,
        }
        if metadata:
            kwargs["metadata"] = {str(k): str(v) for k, v in metadata.items()}
        if self.settings.webhook_url:
            kwargs["webhook"] = {"url": self.settings.webhook_url, "event_types": ["monitor.event.detected"]}
        raw = _dump(self._call("monitor", pricing.MONITOR_COST_PER_RUN[processor], self.sdk.monitor.create, **kwargs))
        return {k: raw.get(k) for k in ("monitor_id", "status", "frequency", "processor", "settings", "metadata", "created_at")} | {
            "webhook": bool(kwargs.get("webhook")),
            "cost_per_run_usd": pricing.MONITOR_COST_PER_RUN[processor],
        }

    def cancel_monitor(self, monitor_id: str) -> dict:
        raw = _dump(self.sdk.monitor.cancel(monitor_id))
        return {"monitor_id": raw.get("monitor_id", monitor_id), "status": raw.get("status")}

    def list_monitors(self) -> list[dict]:
        raw = _dump(self.sdk.monitor.list())
        items = raw if isinstance(raw, list) else (raw.get("monitors") or raw.get("data") or raw.get("items") or [])
        return [{k: m.get(k) for k in ("monitor_id", "status", "frequency", "processor", "settings", "metadata")} for m in items]

    def monitor_events(self, monitor_id: str, *, event_group_id: str | None = None, limit: int | None = None) -> dict:
        kwargs: dict[str, Any] = {}
        if event_group_id:
            kwargs["event_group_id"] = event_group_id
        if limit:
            kwargs["limit"] = int(limit)
        raw = _dump(self.sdk.monitor.events(monitor_id, **kwargs))
        events = []
        for e in raw.get("events") or []:
            out = e.get("output") or {}
            events.append({
                "event_id": e.get("event_id"),
                "event_group_id": e.get("event_group_id"),
                "event_date": e.get("event_date"),
                "event_type": e.get("event_type"),
                "content": out.get("content"),
                "basis": out.get("basis") or [],
            })
        return {"monitor_id": monitor_id, "events": events, "next_cursor": raw.get("next_cursor")}

    # ------------------------------------------------------------------ status
    def status(self) -> dict:
        return {"settings": self.settings.public(), "budget": self.budget.snapshot()}


_intel: ParallelIntel | None = None
_intel_lock = threading.Lock()


def get_intel() -> ParallelIntel:
    """Process-wide client built from the environment."""
    global _intel
    with _intel_lock:
        if _intel is None:
            _intel = ParallelIntel()
        return _intel
