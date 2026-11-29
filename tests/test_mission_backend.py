"""Storage selection must be explicit and fail closed under config drift."""
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch
import os

import pytest
from enterprise import mission_backend as b
from enterprise.mission_control import MissionControl, MissionDenied, MissionError


def test_default_remains_sqlite(tmp_path, monkeypatch):
    monkeypatch.delenv("GARCAR_MISSION_BACKEND", raising=False)
    monkeypatch.setenv("GARCAR_MISSION_DB_PATH", str(tmp_path / "state.sqlite"))
    assert b.backend_name() == "sqlite"
    assert b.backend_configured()
    assert isinstance(b.api_control(), MissionControl)
    with b.cli_control(tmp_path / "state.sqlite") as control:
        assert isinstance(control, MissionControl)


def test_unknown_backend_never_falls_back(monkeypatch):
    monkeypatch.setenv("GARCAR_MISSION_BACKEND", "mystery")
    assert not b.backend_configured()
    with pytest.raises(MissionDenied, match="unknown_mission_backend"):
        b.api_control()


def test_postgres_requires_explicit_staging_ack(monkeypatch):
    monkeypatch.setenv("GARCAR_MISSION_BACKEND", "postgres")
    monkeypatch.setenv("GARCAR_MISSION_PG_DSN", "postgresql://user:pw@host/db?sslmode=verify-full")
    monkeypatch.delenv("GARCAR_MISSION_POSTGRES_ACK", raising=False)
    assert not b.backend_configured()
    with pytest.raises(MissionDenied, match="postgres_not_explicitly_configured"):
        b.api_control()
    with pytest.raises(MissionDenied, match="postgres_not_explicitly_configured"):
        with b.cli_control():
            pass


def test_sqlite_worker_needs_path(monkeypatch):
    monkeypatch.setenv("GARCAR_MISSION_BACKEND", "sqlite")
    with pytest.raises(MissionError, match="sqlite_worker_db_required"):
        with b.cli_control():
            pass


def test_postgres_worker_rejects_sqlite_database_path(monkeypatch):
    monkeypatch.setenv("GARCAR_MISSION_BACKEND", "postgres")
    with pytest.raises(MissionDenied, match="sqlite_path_for_postgres_worker_forbidden"):
        with b.cli_control(Path("/tmp/state.sqlite")):
            pass


def test_api_reuses_bounded_pool_and_detects_config_drift(monkeypatch):
    class FakePg:
        closed = False
        def close(self):
            self.closed = True
    fake = FakePg()
    monkeypatch.setenv("GARCAR_MISSION_BACKEND", "postgres")
    monkeypatch.setenv("GARCAR_MISSION_POSTGRES_ACK", b.POSTGRES_ACK)
    monkeypatch.setenv("GARCAR_MISSION_PG_DSN", "postgresql://user:pw@host/one?sslmode=verify-full")
    b.close_api_pool()
    try:
        with patch.object(b, "_new_pg", return_value=fake) as init:
            assert b.api_control() is fake
            assert b.api_control() is fake
            init.assert_called_once()
            monkeypatch.setenv("GARCAR_MISSION_PG_DSN", "postgresql://user:pw@host/two?sslmode=verify-full")
            with pytest.raises(MissionDenied, match="configuration_changed"):
                b.api_control()
    finally:
        b.close_api_pool()
    assert fake.closed


def test_api_pool_fork_guard(monkeypatch):
    class FakePg:
        def close(self):
            pass
    monkeypatch.setenv("GARCAR_MISSION_BACKEND", "postgres")
    monkeypatch.setenv("GARCAR_MISSION_POSTGRES_ACK", b.POSTGRES_ACK)
    monkeypatch.setenv("GARCAR_MISSION_PG_DSN", "postgresql://user:pw@host/one?sslmode=verify-full")
    b.close_api_pool()
    try:
        with patch.object(b, "_new_pg", return_value=FakePg()):
            b.api_control()
            with patch.object(b.os, "getpid", return_value=os.getpid()+42):
                with pytest.raises(MissionDenied, match="inherited_after_fork"):
                    b.api_control()
    finally:
        b.close_api_pool()
