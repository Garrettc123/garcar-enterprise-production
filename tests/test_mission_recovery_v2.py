"""Offline disaster-recovery rehearsal; never changes live database."""
import hashlib
import sqlite3
from pathlib import Path
import stat

import pytest

from enterprise.mission_control import MissionControl, MissionDenied
from enterprise.mission_ops import backup, rehearse_restore

D=hashlib.sha256(b"backup-only-test-evidence").hexdigest()


def setup(root):
    c=MissionControl(root/"main.sqlite");c.bootstrap()
    m=c.create_mission(tenant="garcar",idempotency_key="backup-test-0001",
        objective="Verify private backup without external side effects",evidence_sha256=D)
    c.set_tenant_suspension(tenant="garcar",suspended=True,
        reason="Freeze ledger before private recovery proof")
    return c,m["mission_id"]


def test_rehearsal_restores_durable_state_and_verifies_chains(tmp_path):
    c,mid=setup(tmp_path)
    b=backup(c,tmp_path/"backup.sqlite")
    result=rehearse_restore(backup_file=tmp_path/"backup.sqlite",
        destination=tmp_path/"restored.sqlite",expected_sha256=b["sha256"])
    assert result["rehearsal_passed"]
    assert result["missions_verified"]==1
    assert result["tenant_control_chains_verified"]==1
    assert result["production_recovery_certified"] is False
    assert not result["offsite_backup_proven"]
    restored=MissionControl(tmp_path/"restored.sqlite")
    assert restored.ready()
    assert restored.tenant_status(tenant="garcar")["execution_suspended"]
    assert restored.timeline(tenant="garcar",mission_id=mid)["verified"]
    assert stat.S_IMODE((tmp_path/"restored.sqlite").stat().st_mode)==0o600


def test_mismatched_backup_digest_creates_no_file(tmp_path):
    c,_=setup(tmp_path)
    b=backup(c,tmp_path/"backup.sqlite")
    dest=tmp_path/"restored.sqlite"
    with pytest.raises(MissionDenied,match="backup_digest_mismatch"):
        rehearse_restore(backup_file=tmp_path/"backup.sqlite",destination=dest,
                         expected_sha256="f"*64)
    assert not dest.exists()


def test_backup_corruption_fails_even_when_hash_recalculated(tmp_path):
    c,_=setup(tmp_path)
    b=backup(c,tmp_path/"backup.sqlite")
    with sqlite3.connect(tmp_path/"backup.sqlite") as db:
        db.execute("UPDATE tenant_events SET kind='FORGED'")
    sha=hashlib.sha256((tmp_path/"backup.sqlite").read_bytes()).hexdigest()
    dest=tmp_path/"restored.sqlite"
    with pytest.raises(MissionDenied,match="tampered_tenant_control_chain"):
        rehearse_restore(backup_file=tmp_path/"backup.sqlite",destination=dest,
                         expected_sha256=sha)
    assert not dest.exists()


def test_never_overwrite_existing_restore(tmp_path):
    c,_=setup(tmp_path)
    b=backup(c,tmp_path/"backup.sqlite")
    dest=tmp_path/"existing.sqlite"
    dest.write_text("private existing file")
    with pytest.raises(MissionDenied,match="absolute_unused_private_destination_required"):
        rehearse_restore(backup_file=tmp_path/"backup.sqlite",destination=dest,
                         expected_sha256=b["sha256"])
    assert dest.read_text()=="private existing file"


def test_restore_to_checkout_blocked(tmp_path):
    c,_=setup(tmp_path)
    b=backup(c,tmp_path/"backup.sqlite")
    repo=tmp_path/"repo"; (repo/".git").mkdir(parents=True)
    with pytest.raises(MissionDenied,match="output_inside_git_checkout"):
        rehearse_restore(backup_file=tmp_path/"backup.sqlite",destination=repo/"restored.sqlite",
                         expected_sha256=b["sha256"])


def test_backup_old_schema_before_migration(tmp_path):
    c,_=setup(tmp_path)
    with sqlite3.connect(c.path) as db:
        db.execute("DROP TABLE tenant_events")
        db.execute("DROP TABLE tenant_runtime")
    legacy=backup(c,tmp_path/"old.sqlite")
    assert legacy["legacy_schema"]
    assert legacy["tenant_control_chains_verified"]==0
    old_rehearsal=rehearse_restore(backup_file=tmp_path/"old.sqlite",
        destination=tmp_path/"old_recovered.sqlite",expected_sha256=legacy["sha256"])
    assert old_rehearsal["rehearsal_passed"]
    assert not MissionControl(tmp_path/"old_recovered.sqlite").ready()
