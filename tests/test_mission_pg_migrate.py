"""Offline migration: never read live DB, never export an active tenant."""
import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from enterprise.mission_control import MissionControl, MissionDenied
from enterprise.mission_ops import backup
from enterprise.mission_pg_migrate import export_backup, _read_bundle, IMPORT_ACK, _hash_file


def fixture_source(root: Path):
    source = MissionControl(root / "source.sqlite3")
    source.bootstrap()
    mission = source.create_mission(tenant="garcar",idempotency_key="migration-001",
        objective="Review authorized internal research records",evidence_sha256="a"*64)["mission_id"]
    step = source.propose(tenant="garcar",mission_id=mission,action_key="review-0001",
        capability="ANALYZE_EVIDENCE",input_sha256="b"*64)["step_id"]
    source.decide(tenant="garcar",step_id=step,approve=True,
        decision_note="Approved internal source inspection")
    return source, mission, step


def test_export_refuses_unsuspended_sqlite_backup(tmp_path):
    source,_,_=fixture_source(tmp_path)
    info=backup(source,tmp_path / "source-copy.sqlite3")
    with pytest.raises(MissionDenied,match="source_tenants_must_be_explicitly_suspended"):
        export_backup(source=tmp_path/"source-copy.sqlite3",expected_source_sha256=info["sha256"],
            output=tmp_path/"migration.json")
    assert not (tmp_path/"migration.json").exists()


def test_export_preserves_verifiable_chains_and_no_restart(tmp_path):
    source,mid,sid=fixture_source(tmp_path)
    source.set_tenant_suspension(tenant="garcar",suspended=True,
                                 reason="Owner authorized offline migration freeze")
    info=backup(source,tmp_path / "source-copy.sqlite3")
    out=tmp_path/"bundle.json"
    result=export_backup(source=tmp_path/"source-copy.sqlite3",
            expected_source_sha256=info["sha256"],output=out)
    assert result["counts"]["missions"]==1
    assert result["counts"]["steps"]==1
    assert result["counts"]["mission_events"]==3
    assert result["target_all_suspended"] is True
    assert result["export_sha256"]==_hash_file(out)
    payload=_read_bundle(out,result["export_sha256"])
    assert payload["rows"]["missions"][0]["id"]==mid
    assert payload["rows"]["steps"][0]["id"]==sid
    assert payload["rows"]["steps"][0]["status"]=="READY"
    assert payload["rows"]["tenant_runtime"][0]["suspended"]==1
    assert json.dumps(payload).find('"lease_token_hash": null')>=0
    with pytest.raises(MissionDenied):
        export_backup(source=tmp_path/"source-copy.sqlite3",expected_source_sha256=info["sha256"],output=out)


def test_rejects_corrupted_source_and_bundle(tmp_path):
    source,_,_=fixture_source(tmp_path)
    source.set_tenant_suspension(tenant="garcar",suspended=True,
                                 reason="Operator offline source freeze")
    info=backup(source,tmp_path/"source-copy.sqlite3")
    path=tmp_path/"bundle.json"
    result=export_backup(source=tmp_path/"source-copy.sqlite3",
                         expected_source_sha256=info["sha256"],output=path)
    with pytest.raises(MissionDenied,match="hash_mismatch"):
        _read_bundle(path,"0"*64)
    original=path.read_bytes()
    path.write_bytes(original.replace(b'"READY"',b'"RUNNING"'))
    with pytest.raises(MissionDenied,match="hash_mismatch"):
        _read_bundle(path,result["export_sha256"])
    with pytest.raises(MissionDenied,match="hash_mismatch"):
        export_backup(source=tmp_path/"source-copy.sqlite3",expected_source_sha256="f"*64,
                      output=tmp_path/"invalid.json")
