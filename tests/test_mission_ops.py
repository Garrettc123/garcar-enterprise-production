"""Privileged offline operations, no simulated payments or network actions."""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat

import pytest

from enterprise.mission_control import MissionControl,MissionDenied
from enterprise.mission_ops import backup, checkpoint, verify_checkpoint
from enterprise.mission_ops_cli import main as ops_main

D=hashlib.sha256(b"test fixture evidence").hexdigest()
KEY=b"test-only-distinct-audit-signing-key-00000"

@pytest.fixture
def state(tmp_path):
    control=MissionControl(tmp_path/"ledger.sqlite")
    control.bootstrap()
    mission=control.create_mission(tenant="garcar",idempotency_key="test-mission-key-0001",
                  objective="Analyze only permitted internal data for buyer readiness",evidence_sha256=D)
    return control, mission["mission_id"], tmp_path


def test_sqlite_backup_readable_and_private(state):
    control,mid,folder=state
    dest=folder/"backup.sqlite"
    info=backup(control,dest)
    assert dest.is_file()
    assert stat.S_IMODE(dest.stat().st_mode)==0o600
    assert len(info["sha256"])==64
    assert info["missions_verified"]==1
    assert not info["production_restore_validated"]
    restored=MissionControl(dest)
    assert restored.ready()
    assert restored.snapshot(tenant="garcar",mission_id=mid)["objective"].startswith("Analyze only")
    assert restored.timeline(tenant="garcar",mission_id=mid)["verified"]


def test_backup_refuses_overwrite(state):
    control,mid,folder=state
    dest=folder/"backup.sqlite"
    backup(control,dest)
    with pytest.raises(MissionDenied):backup(control,dest)


def test_backup_refuses_git_directory(state):
    control,mid,folder=state
    repo=folder/"git-clone";(repo/".git").mkdir(parents=True)
    with pytest.raises(MissionDenied,match="output_inside_git_checkout"):
        backup(control,repo/"backup.sqlite")


def test_backup_detects_corrupted_chain_and_removes_output(state):
    control,mid,folder=state
    with sqlite3.connect(control.path) as db:
        db.execute("UPDATE mission_events SET kind='FORGED' WHERE mission_id=?",(mid,))
    dest=folder/"backup.sqlite"
    with pytest.raises(MissionDenied,match="tampered_audit_chain"):
        backup(control,dest)
    assert not dest.exists()


def test_checkpoint_signature_and_verification(state):
    control,mid,folder=state
    dest=folder/"anchor.json"
    out=checkpoint(control=control,tenant="garcar",mission_id=mid,destination=dest,signing_key=KEY)
    assert out["last_sequence"]==1
    assert not out["independent_external_anchor"]
    assert stat.S_IMODE(dest.stat().st_mode)==0o600
    result=verify_checkpoint(control=control,source=dest,signing_key=KEY)
    assert result["verified"]
    assert not result["external_anchor_verified"]


def test_checkpoint_remains_valid_when_more_events_added(state):
    control,mid,folder=state; dest=folder/"anchor.json"
    checkpoint(control=control,tenant="garcar",mission_id=mid,destination=dest,signing_key=KEY)
    control.propose(tenant="garcar",mission_id=mid,action_key="step-0001",capability="CHECK_POLICY",input_sha256=D)
    assert verify_checkpoint(control=control,source=dest,signing_key=KEY)["verified"]


def test_checkpoint_tampering_fails(state):
    control,mid,folder=state;dest=folder/"anchor.json"
    checkpoint(control=control,tenant="garcar",mission_id=mid,destination=dest,signing_key=KEY)
    content=json.loads(dest.read_text())
    content["checkpoint"]["tenant"]="client-a"
    dest.write_text(json.dumps(content))
    with pytest.raises(MissionDenied,match="signature_invalid"):
        verify_checkpoint(control=control,source=dest,signing_key=KEY)


def test_checkpoint_wrong_key_fails(state):
    control,mid,folder=state;dest=folder/"anchor.json"
    checkpoint(control=control,tenant="garcar",mission_id=mid,destination=dest,signing_key=KEY)
    with pytest.raises(MissionDenied):
        verify_checkpoint(control=control,source=dest,signing_key=b"different-test-signing-key-12345678")


def test_checkpoint_matches_unchanged_database_event(state):
    control,mid,folder=state;dest=folder/"anchor.json"
    checkpoint(control=control,tenant="garcar",mission_id=mid,destination=dest,signing_key=KEY)
    with sqlite3.connect(control.path) as db:
        db.execute("UPDATE mission_events SET event_hash=? WHERE mission_id=?",("a"*64,mid))
    with pytest.raises(MissionDenied,match="database_audit_chain_invalid"):
        verify_checkpoint(control=control,source=dest,signing_key=KEY)


def test_no_key_for_checkpoint_fails(state,monkeypatch):
    control,mid,folder=state
    monkeypatch.delenv("GARCAR_MISSION_AUDIT_SIGNING_KEY",raising=False)
    with pytest.raises(MissionDenied,match="audit_signing_key_unconfigured"):
        checkpoint(control=control,tenant="garcar",mission_id=mid,destination=folder/"anchor.json")


def test_checkpoint_refuses_relative_destination(state):
    control,mid,folder=state
    with pytest.raises(MissionDenied,match="absolute_unused_private_destination_required"):
        checkpoint(control=control,tenant="garcar",mission_id=mid,destination=Path("anchor.json"),signing_key=KEY)


def test_checkpoint_does_not_auto_reanchor_tampered_event(state):
    control,mid,folder=state
    with sqlite3.connect(control.path) as db:
        db.execute("UPDATE mission_events SET kind='FAKE' WHERE mission_id=?",(mid,))
    with pytest.raises(MissionDenied,match="unverified_or_empty_chain"):
        checkpoint(control=control,tenant="garcar",mission_id=mid,destination=folder/"anchor.json",signing_key=KEY)


def test_cli_backup_without_any_external_actions(state,monkeypatch,capsys):
    import sys
    control,mid,folder=state
    monkeypatch.setattr(sys,"argv",["mission_ops","--db",str(control.path),"backup","--output",str(folder/"backup.sqlite")])
    assert ops_main()==0
    out=json.loads(capsys.readouterr().out)
    assert out["status"]=="ok" and out["missions_verified"]==1
    assert not out["production_restore_validated"]


def test_cli_signature_key_unavailable_is_bounded(state,monkeypatch,capsys):
    import sys
    control,mid,folder=state
    monkeypatch.delenv("GARCAR_MISSION_AUDIT_SIGNING_KEY",raising=False)
    monkeypatch.setattr(sys,"argv",["mission_ops","--db",str(control.path),"checkpoint",
            "--tenant","garcar","--mission",mid,"--output",str(folder/"anchor.json")])
    assert ops_main()==1
    result=json.loads(capsys.readouterr().out)
    assert result["status"]=="blocked"
    assert not (folder/"anchor.json").exists()
