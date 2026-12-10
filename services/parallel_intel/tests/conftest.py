import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from garcar_parallel.budget import DailyBudget  # noqa: E402
from garcar_parallel.client import ParallelIntel  # noqa: E402
from garcar_parallel.config import Settings  # noqa: E402

WEBHOOK_SECRET = "whsec_" + "dGVzdC1vbmx5LXdlYmhvb2stc2VjcmV0LWtleQ=="  # base64("test-only-webhook-secret-key")


class FakeStatusError(Exception):
    def __init__(self, status_code, body=None):
        super().__init__(f"status {status_code}")
        self.status_code = status_code
        self.body = body


class FakeSDK:
    """Records every call; returns documented response shapes."""

    def __init__(self):
        self.calls = []
        self.fail_next = None
        self.responses = SimpleNamespace(create=self._rec("responses.create", self._response))
        self.task_run = SimpleNamespace(
            create=self._rec("task_run.create", lambda **k: {"run_id": "trun_1", "status": "queued", "processor": k["processor"]}),
            result=self._rec("task_run.result", self._task_result),
            retrieve=self._rec("task_run.retrieve", lambda run_id: {"run_id": run_id, "status": "running", "is_active": True}),
        )
        self.decisions = SimpleNamespace(create=self._rec("decisions.create", self._decision))
        self.monitor = SimpleNamespace(
            create=self._rec("monitor.create", lambda **k: {"monitor_id": "monitor_1", "status": "active", **k}),
            cancel=self._rec("monitor.cancel", lambda mid: {"monitor_id": mid, "status": "cancelled"}),
            list=self._rec("monitor.list", lambda: {"monitors": [{"monitor_id": "monitor_1", "status": "active"}]}),
            events=self._rec("monitor.events", lambda mid, **k: {"events": [{
                "event_id": "mevt_1", "event_group_id": k.get("event_group_id"), "event_date": "2026-12-09",
                "event_type": "event_stream", "output": {"type": "text", "content": "Hail reported in Cleburne.",
                "basis": [{"field": "output", "citations": [{"url": "https://example.gov/storm"}]}]}}]}),
        )
        self.search = self._rec("search", self._search)
        self.extract = self._rec("extract", self._extract)

    def _rec(self, name, fn):
        def wrapper(*a, **k):
            self.calls.append((name, a, k))
            if self.fail_next:
                exc, self.fail_next = self.fail_next, None
                raise exc
            return fn(*a, **k)
        return wrapper

    @staticmethod
    def _search(**k):
        return {"search_id": "search_1", "session_id": "session_1", "warnings": None, "results": [
            {"url": f"https://example.com/{i}", "title": f"Result {i}", "publish_date": None,
             "excerpts": [f"excerpt {i}"]} for i in range(5)]}

    @staticmethod
    def _extract(**k):
        return {"extract_id": "extract_1", "session_id": k.get("session_id"), "warnings": None,
                "results": [{"url": u, "title": "Page", "excerpts": ["page text"]} for u in k["urls"][:-1]],
                "errors": [{"url": k["urls"][-1], "error_type": "fetch_failed"}]}

    @staticmethod
    def _response(**k):
        return {"id": "resp_1", "status": "completed", "effort_used": k["reasoning"]["effort"], "output": [
            {"type": "web_search_call"},
            {"type": "message", "content": [{"type": "output_text", "text": "Answer text.", "annotations": [
                {"type": "url_citation", "url": "https://source.example", "title": "Src", "start_index": 0, "end_index": 12}]}]}]}

    @staticmethod
    def _task_result(run_id, api_timeout=None):
        return {"run": {"run_id": run_id, "status": "completed", "processor": "base"},
                "output": {"type": "json", "content": {"business_name": "Acme Roofing", "website": "https://acme.example"},
                           "basis": [{"field": "website", "citations": [{"url": "https://acme.example"}], "confidence": "high"}]}}

    @staticmethod
    def _decision(state, questions):
        return {"decision_id": "decisions_1", "mode": "fast", "citations": [{"url": "https://acme.example", "excerpts": []}],
                "answers": {name: ({"type": "noul", "noul": 0.9} if i == 0 else {"type": "refusal"})
                            for i, name in enumerate(questions)}}


@pytest.fixture
def sdk():
    return FakeSDK()


@pytest.fixture
def make_intel(sdk, tmp_path):
    count = iter(range(1000))

    def _make(**overrides):
        settings = Settings(api_key="test-only-key", webhook_secret=WEBHOOK_SECRET,
                            webhook_url="https://hooks.example/api/research/webhooks/parallel",
                            **overrides)
        budget = DailyBudget(settings.daily_budget_usd, str(tmp_path / f"budget{next(count)}.json"))
        return ParallelIntel(settings, sdk=sdk, budget=budget)
    return _make
