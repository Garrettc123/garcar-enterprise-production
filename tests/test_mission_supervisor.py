"""Local loop-style advisory agent tests; all records are non-customer fixtures."""
import hashlib
import json
import os
from pathlib import Path

import pytest

from enterprise.mission_control import MissionControl, MissionDenied, MissionError
from enterprise.mission_supervisor import sweep


@pytest.fixture
def setup(tmp_path):
    control=MissionControl(tmp_path/"state.sqlite")
    control.bootstrap()
    source_bytes=b'{"fixture":"deterministic local analysis"}'
    digest=hashlib.sha256(source_bytes).hexdigest()
    mission=control.create_mission(tenant="garcar",idempotency_key="sweep-mission-0001",
                objective="Process only previously authorized evidence internally",evidence_sha256=digest)
    inp=tmp_path/"input";out=tmp_path/"output"
    inp.mkdir(mode=0o700);out.mkdir(mode=0o700)
    (inp/(digest+".json")).write_bytes(source_bytes)
    return control,mission["mission_id"],inp,out,digest


def add(control,mid,digest,index,approve=True):
    p=control.propose(tenant="garcar",mission_id=mid,action_key=f"job-{index:04d}",
        capability="ANALYZE_EVIDENCE",input_sha256=digest)
    if approve:
        control.decide(tenant="garcar",step_id=p["step_id"],approve=True,
             decision_note="Operator approves bounded internal analysis")
    return p["step_id"]


def test_processes_approved_real_local_work_once(setup):
    c,mid,inp,out,digest=setup
    step=add(c,mid,digest,1)
    r=sweep(control=c,tenant="garcar",worker_id="worker-0001",input_dir=inp,output_dir=out)
    assert r["succeeded"]==1 and r["external_actions"]==0
    result=json.loads((out/(step+".json")).read_text())
    assert result["record_count"]==1 and result["verified_buyer_count"] is None
    assert c.worker_step(tenant="garcar",step_id=step)["status"]=="SUCCEEDED"
    assert c.timeline(tenant="garcar",mission_id=mid)["verified"]
    assert sweep(control=c,tenant="garcar",worker_id="worker-0001",input_dir=inp,output_dir=out)["succeeded"]==0


def test_does_not_touch_unapproved_steps(setup):
    c,mid,inp,out,digest=setup;step=add(c,mid,digest,1,approve=False)
    r=sweep(control=c,tenant="garcar",worker_id="worker-0001",input_dir=inp,output_dir=out)
    assert r["inspected"]==0
    assert c.worker_step(tenant="garcar",step_id=step)["status"]=="WAITING_APPROVAL"


def test_missing_source_does_not_synthesize_data(setup):
    c,mid,inp,out,digest=setup;step=add(c,mid,digest,1)
    (inp/(digest+".json")).unlink()
    r=sweep(control=c,tenant="garcar",worker_id="worker-0001",input_dir=inp,output_dir=out)
    assert r["skipped"]==1 and r["succeeded"]==0
    assert c.worker_step(tenant="garcar",step_id=step)["status"]=="READY"


def test_kill_blocks_sweep_without_output(setup,monkeypatch):
    c,mid,inp,out,digest=setup;step=add(c,mid,digest,1)
    kill=inp.parent/"HALT";kill.write_text("off")
    monkeypatch.setenv("GARCAR_MISSION_KILL_FILE",str(kill))
    r=sweep(control=c,tenant="garcar",worker_id="worker-0001",input_dir=inp,output_dir=out)
    assert r["failed"]==1 and r["succeeded"]==0
    assert c.worker_step(tenant="garcar",step_id=step)["status"]=="READY"
    assert not (out/(step+".json")).exists()


def test_bounded_limit(setup):
    c,mid,inp,out,digest=setup
    for i in range(3):add(c,mid,digest,i)
    r=sweep(control=c,tenant="garcar",worker_id="worker-0001",input_dir=inp,output_dir=out,limit=2)
    assert r["inspected"]==2 and r["succeeded"]==2
    assert c.list_steps(tenant="garcar",status="READY")["steps"] and len(c.list_steps(tenant="garcar",status="READY")["steps"])==1


def test_refuses_public_output_directory(setup):
    c,mid,inp,out,digest=setup
    out.chmod(0o755)
    with pytest.raises(MissionDenied):
        sweep(control=c,tenant="garcar",worker_id="worker-0001",input_dir=inp,output_dir=out)


def test_refuses_git_checkout_paths(setup):
    c,mid,inp,out,digest=setup
    repo=inp.parent/"checkout"
    (repo/".git").mkdir(parents=True)
    with pytest.raises(MissionDenied,match="private_directory_inside_git"):
        sweep(control=c,tenant="garcar",worker_id="worker-0001",input_dir=inp,output_dir=repo/"output")


@pytest.mark.parametrize("limit",[0,-1,21,1.5,True])
def test_refuses_invalid_limits(setup,limit):
    c,mid,inp,out,digest=setup
    with pytest.raises(MissionError):sweep(control=c,tenant="garcar",worker_id="worker-0001",input_dir=inp,output_dir=out,limit=limit)
