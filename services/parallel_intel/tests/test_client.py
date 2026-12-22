import pytest

from conftest import FakeStatusError
from garcar_parallel import BudgetExceeded, CostGuardError, NotConfigured, ParallelIntel, TaskPending
from garcar_parallel.budget import DailyBudget
from garcar_parallel.config import Settings


def test_search_sends_required_fields_and_fast_mode(make_intel, sdk):
    intel = make_intel()
    out = intel.search("Find DFW roofing contractors with storm work", ["DFW roofing contractors", "Fort Worth storm roofing"],
                       include_domains=["bbb.org"], after_date="2026-01-01", max_results=12)
    name, _, kwargs = sdk.calls[-1]
    assert name == "search"
    assert kwargs["mode"] == "fast"
    assert kwargs["search_queries"] == ["DFW roofing contractors", "Fort Worth storm roofing"]
    assert kwargs["advanced_settings"] == {"max_results": 12,
                                           "source_policy": {"include_domains": ["bbb.org"], "after_date": "2026-01-01"}}
    assert out["results"][0]["url"] == "https://example.com/0"
    # $0.001 base + 2 extra results x $0.001
    assert intel.budget.snapshot()["spent_usd_estimate"] == pytest.approx(0.003)


def test_search_requires_queries(make_intel):
    with pytest.raises(ValueError):
        make_intel().search("objective", ["  "])


def test_extract_reports_failed_urls_and_reuses_session(make_intel, sdk):
    out = make_intel().extract(["https://a.example", "https://b.example"], "facts", session_id="session_1")
    assert out["errors"] == [{"url": "https://b.example", "error_type": "fetch_failed"}]
    assert sdk.calls[-1][2]["session_id"] == "session_1"
    with pytest.raises(ValueError):
        make_intel().extract(["ftp://nope"])


def test_research_chains_search_then_extract(make_intel, sdk):
    out = make_intel().research("obj", ["q one two"], read_top=2)
    assert [c[0] for c in sdk.calls] == ["search", "extract"]
    assert sdk.calls[1][2]["urls"] == ["https://example.com/0", "https://example.com/1"]
    assert sdk.calls[1][2]["session_id"] == "session_1"
    assert out["pages"]["results"]


def test_answer_parses_text_citations_and_sends_bearer(make_intel, sdk):
    out = make_intel().answer("Who is the CEO of Acme?")
    kwargs = sdk.calls[-1][2]
    assert kwargs["model"] == "parallel" and kwargs["reasoning"] == {"effort": "low"}
    assert kwargs["extra_headers"]["Authorization"] == "Bearer test-only-key"
    assert out["text"] == "Answer text."
    assert out["citations"][0]["url"] == "https://source.example"
    assert out["web_searches"] == 1


def test_task_processor_ceiling_blocks_expensive_tiers(make_intel, sdk):
    intel = make_intel()
    with pytest.raises(CostGuardError):
        intel.create_task("x", "y", processor="pro")
    with pytest.raises(CostGuardError):
        intel.create_task("x", "y", processor="core-fast")
    assert sdk.calls == []  # nothing sent, nothing charged
    run = intel.create_task({"company": "Acme"}, "website", processor="base-fast")
    assert run["run_id"] == "trun_1" and run["webhook"] is True
    assert sdk.calls[-1][2]["webhook"]["event_types"] == ["task_run.status"]


def test_task_result_maps_408_to_pending(make_intel, sdk):
    intel = make_intel()
    sdk.fail_next = FakeStatusError(408)
    with pytest.raises(TaskPending):
        intel.task_result("trun_1", wait_seconds=1)
    res = intel.task_result("trun_1")
    assert res["status"] == "completed" and res["content"]["business_name"] == "Acme Roofing"
    assert res["basis"][0]["confidence"] == "high"


def test_decide_flags_refusals(make_intel):
    out = make_intel().decide({"company": "Acme"}, {"a": {"type": "noul", "instructions": "?"},
                                                    "b": {"type": "noul", "instructions": "?"}})
    assert out["answers"]["a"]["noul"] == 0.9
    assert out["refused"] == ["b"]


def test_monitor_create_uses_webhook_and_blocks_core(make_intel, sdk):
    intel = make_intel()
    out = intel.create_monitor("DFW hail damage reports", location="US", metadata={"preset": "x"})
    kwargs = sdk.calls[-1][2]
    assert kwargs["type"] == "event_stream" and kwargs["processor"] == "lite" and kwargs["frequency"] == "1d"
    assert kwargs["settings"]["advanced_settings"] == {"location": "US"}
    assert kwargs["webhook"]["event_types"] == ["monitor.event.detected"]
    assert out["monitor_id"] == "monitor_1" and out["cost_per_run_usd"] == 0.003
    with pytest.raises(CostGuardError):
        intel.create_monitor("q", processor="core")
    assert intel.list_monitors()[0]["monitor_id"] == "monitor_1"
    assert intel.monitor_events("monitor_1", event_group_id="g")["events"][0]["content"].startswith("Hail")


def test_budget_cap_blocks_and_refunds_on_4xx(make_intel, sdk):
    intel = make_intel(daily_budget_usd=0.0015)
    intel.search("o", ["q a b"])
    with pytest.raises(BudgetExceeded):
        intel.search("o", ["q a b"])
    assert len([c for c in sdk.calls if c[0] == "search"]) == 1
    intel2 = make_intel(daily_budget_usd=1.0)
    sdk.fail_next = FakeStatusError(422, {"detail": "bad"})
    with pytest.raises(FakeStatusError):
        intel2.search("o", ["q a b"])
    assert intel2.budget.snapshot()["spent_usd_estimate"] == 0


def test_budget_persists_across_instances(tmp_path):
    path = str(tmp_path / "b.json")
    DailyBudget(1.0, path).charge("search", 0.25)
    assert DailyBudget(1.0, path).snapshot()["spent_usd_estimate"] == 0.25


def test_missing_key_raises_not_configured(tmp_path):
    intel = ParallelIntel(Settings(api_key=None), budget=DailyBudget(1.0))
    with pytest.raises(NotConfigured):
        intel.search("o", ["q"])
    assert "api_key" not in intel.status()["settings"]
