"""Autonomy boundaries tested using isolated local evidence, no provider calls."""
import hashlib
import json
from pathlib import Path

import pytest

from enterprise.mission_autonomy import run_bounded, AUTONOMY_MODE
from enterprise.mission_control import MissionControl, MissionDenied, MissionError


@pytest.fixture
def local(tmp_path, monkeypatch):
    c = MissionControl(tmp_path / "ledger.sqlite")
    c.bootstrap()
    src = tmp_path / "inputs"
    dst = tmp_path / "outputs"
    src.mkdir(mode=0o700); dst.mkdir(mode=0o700)
    raw = b'{"evidence":"private internal classification only"}'
    digest = hashlib.sha256(raw).hexdigest()
    (src / (digest + ".json")).write_bytes(raw)
    mission = c.create_mission(tenant="garcar", idempotency_key="autonomy-test-mission-01",
        objective="Analyze privately authorized evidence from a supplied source", evidence_sha256=digest)
    step = c.propose(tenant="garcar", mission_id=mission["mission_id"], action_key="analysis-0001",
        capability="ANALYZE_EVIDENCE", input_sha256=digest)
    monkeypatch.setenv("GARCAR_MISSION_AUTONOMY_MODE", AUTONOMY_MODE)
    return c,src,dst,step["step_id"]


def runner(local, **kwargs):
    c,src,dst,_ = local
    return run_bounded(control=c, tenant="garcar", worker_id="worker-autonomy-0001",
        input_dir=src, output_dir=dst, **({"max_cycles": 1} | kwargs))


def test_refuses_optin_missing(local,monkeypatch):
    monkeypatch.delenv("GARCAR_MISSION_AUTONOMY_MODE")
    with pytest.raises(MissionDenied, match="bounded_autonomy_not_enabled"):
        runner(local)


def test_no_execution_without_approved_step(local):
    result = runner(local)
    assert result["cycles"] == 1 and result["succeeded"] == 0
    assert result["external_actions"] == 0
    assert result["halt_reason"] == "no_approved_steps"
    assert not list(local[2].iterdir())


def test_executes_only_approved_digest_pinned_action(local):
    c,_,dst,step_id=local
    c.decide(tenant="garcar",step_id=step_id,approve=True,decision_note="Authorized private local evaluation")
    result = runner(local)
    assert result["succeeded"] == 1 and result["external_actions"] == 0
    payload=json.loads((dst/(step_id+".json")).read_text())
    assert payload["record_count"] == 1
    assert payload["verified_buyer_count"] is None
    assert c.worker_step(tenant="garcar",step_id=step_id)["status"] == "SUCCEEDED"
    assert c.tenant_timeline(tenant="garcar")["verified"]


def test_finite_cycles_no_resends(local):
    c,_,_,sid=local
    c.decide(tenant="garcar",step_id=sid,approve=True,decision_note="Authorized private local evaluation")
    sleeps=[]
    result=run_bounded(control=c,tenant="garcar",worker_id="worker-autonomy-0001",
       input_dir=local[1],output_dir=local[2],max_cycles=3,sleeper=sleeps.append)
    assert result["cycles"] == 2 and result["succeeded"] == 1
    assert result["halt_reason"] == "no_approved_steps"
    assert sleeps == [60]


def test_tenant_suspension_stops_before_work(local):
    c,_,dst,step_id=local
    c.set_tenant_suspension(tenant="garcar",suspended=True,reason="Operator incident hard stop")
    result=runner(local)
    assert result["status"]=="stopped_for_review" and result["cycles"]==0
    assert not list(dst.iterdir())


def test_audit_integrity_failclosed(local, monkeypatch):
    c,_,_,_=local
    monkeypatch.setattr(c,"tenant_timeline",lambda **k:{"verified":False})
    with pytest.raises(MissionDenied, match="audit_integrity"):
        runner(local)


def test_operator_stop_interrupts_between_sweeps(local):
    c,src,dst,step_id=local
    c.decide(tenant="garcar",step_id=step_id,approve=True,
             decision_note="Approved internal action before operator stop")
    outcomes=iter([False,True])
    result=run_bounded(control=c,tenant="garcar",worker_id="worker-autonomy-0001",
       input_dir=src,output_dir=dst,max_cycles=3,sleeper=lambda x:None,
       stopped=lambda:next(outcomes))
    assert result["cycles"]==1 and result["halt_reason"]=="operator_stop_requested"


@pytest.mark.parametrize("field,value", [( "max_cycles",0),( "max_cycles",13),
   ("interval_seconds",59),("interval_seconds",3601),("limit",0),("limit",21)])
def test_invalid_bounds(local,field,value):
    with pytest.raises(MissionError):runner(local,**{field:value})


def test_refuses_public_and_same_paths(local):
    c,src,dst,_=local
    dst.chmod(0o755)
    with pytest.raises(MissionDenied):runner(local)
    dst.chmod(0o700)
    with pytest.raises(MissionDenied):run_bounded(control=c,tenant="garcar",worker_id="worker-autonomy-0001",
                         input_dir=src,output_dir=src)


def test_supervisor_cli_import_is_present():
    from enterprise import mission_supervisor
    assert callable(mission_supervisor.cli_control)


def test_no_new_external_capabilities():
    from enterprise.mission_control import CAPABILITIES
    assert CAPABILITIES == frozenset({"ANALYZE_EVIDENCE", "PREPARE_UNSENT_DRAFT", "REVIEW_SCOPE", "CHECK_POLICY"})
