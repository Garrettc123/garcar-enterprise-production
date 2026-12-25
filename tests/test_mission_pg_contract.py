"""Offline checks that cannot be substituted for real PostgreSQL integration."""
import ast
from pathlib import Path
import pytest
from enterprise.mission_pg import DDL, MissionPgControl
from enterprise.mission_control import MissionError


def test_schema_enforces_tenant_boundaries():
    joined = '\n'.join(DDL)
    assert 'PRIMARY KEY (tenant,id)' in joined
    assert 'FOREIGN KEY (tenant, mission_id)' in joined
    assert 'PRIMARY KEY (tenant,mission_id,seq)' in joined
    assert 'REFERENCES mission_pg_tenant_runtime(tenant)' in joined
    assert 'CREATE TABLE mission_pg_schema_versions' in joined


def test_sql_uses_skip_locked_for_queue():
    ast.parse(Path(__file__).parents[1].joinpath('enterprise/mission_pg.py').read_text())
    # PostgreSQL's correct clause order is LIMIT first, then FOR UPDATE.
    source=Path(__file__).parents[1].joinpath('enterprise/mission_pg.py').read_text()
    assert 'LIMIT 1 FOR UPDATE SKIP LOCKED' in source
    assert 'FOR UPDATE SKIP LOCKED LIMIT' not in source


def test_pool_bounds_validate_before_driver_import():
    with pytest.raises(MissionError, match='invalid_bounded_pool_size'):
        MissionPgControl(dsn='postgresql://u@127.0.0.1/db',min_connections=9,max_connections=9,allow_insecure_loopback=True)
    with pytest.raises(MissionError, match='postgres_dsn_required'):
        MissionPgControl(dsn='',allow_insecure_loopback=True)


def test_never_imports_external_action_providers():
    source=Path(__file__).parents[1].joinpath('enterprise/mission_pg.py').read_text()
    for forbidden in ('stripe_api_write','send_email(', 'execute_shell(', 'order_create(', 'ccxt'):
        assert forbidden not in source
