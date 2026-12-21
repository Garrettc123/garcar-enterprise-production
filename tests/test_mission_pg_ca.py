"""CA bootstrap pins the staging database CA by fingerprint and fails closed."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from enterprise import mission_pg_ca
from enterprise.mission_pg_ca import CaBootstrapError, ensure_ca, fingerprint_of_pem, normalize_fingerprint, plan

# Throwaway self-signed test CAs (no private keys kept).
CA_A = """-----BEGIN CERTIFICATE-----
MIIBxDCCAUqgAwIBAgIUOyYgL9LmbIFD/mvwTd20446hHYAwCgYIKoZIzj0EAwIw
GTEXMBUGA1UEAwwOcm9vdC1jYS10ZXN0LWEwHhcNMjYxMjA4MDMyOTQ2WhcNMzYx
MjA1MDMyOTQ2WjAZMRcwFQYDVQQDDA5yb290LWNhLXRlc3QtYTB2MBAGByqGSM49
AgEGBSuBBAAiA2IABLs2rh1o4RJieTWdL0vwXIYIuuJEU36RLTG8e8iMOiIjFG4v
rtyo1JpTZmGQj7cABYU49Q8niFGHpEWBxsOUyZr2cYM94092enIL067KpY3/Kitx
HKWSJ7hr/RIesv8VnKNTMFEwHQYDVR0OBBYEFGiXVT7Cu2LLqDyqq52FVf+vI5zN
MB8GA1UdIwQYMBaAFGiXVT7Cu2LLqDyqq52FVf+vI5zNMA8GA1UdEwEB/wQFMAMB
Af8wCgYIKoZIzj0EAwIDaAAwZQIxAIqNjk+xEsa6UTZzOp8hHi9rIpDl6R1YC58R
Ueq7N2AO0g8uwSNQrnbsoLlhLAPjQQIwGfz5fPwuglfKdNoocGOWctMfRHX8SLH9
mtfbJdoL9TZaguIpGMo3Mp+RJQ2SzfoJ
-----END CERTIFICATE-----
"""
CA_B = """-----BEGIN CERTIFICATE-----
MIIBxDCCAUqgAwIBAgIUBdRFb28pKvRx25UDnsUjHjo3VL0wCgYIKoZIzj0EAwIw
GTEXMBUGA1UEAwwOcm9vdC1jYS10ZXN0LWIwHhcNMjYxMjA4MDMyOTQ2WhcNMzYx
MjA1MDMyOTQ2WjAZMRcwFQYDVQQDDA5yb290LWNhLXRlc3QtYjB2MBAGByqGSM49
AgEGBSuBBAAiA2IABO2AlWc7aNGJX7REaG6u+D+GClznz6K5WY7gF3gP3sgksEp3
I9Uv5mF45TrUc80xIiIUsLHr0esKoRJGPHvgDTB9NwdNcWR4BqgDv09uwSZav03U
qCYr3LnC1USS6Jt4CKNTMFEwHQYDVR0OBBYEFJS3lqBl9Igl15miAyQetC8pIqXO
MB8GA1UdIwQYMBaAFJS3lqBl9Igl15miAyQetC8pIqXOMA8GA1UdEwEB/wQFMAMB
Af8wCgYIKoZIzj0EAwIDaAAwZQIxALtt7KGAT2lydyO4HRazyJGK9+oTZU5XkekX
N22awOrA4HVs4o9LSRT6j/kDic33OAIwQxtOL5S5YPSMoTJ6laODRVnZqceJDBcH
oO0UVwfVuiMKv4QoJrAJJWpdtS/hEQyI
-----END CERTIFICATE-----
"""
CA_A_FINGERPRINT = "B8:D2:77:47:0E:92:B5:4A:88:C2:B9:6E:15:31:F6:87:6F:72:F0:40:07:D0:C3:74:95:D1:BC:2D:F2:69:50:AC"


def env(tmp_path: Path, **overrides):
    base = {
        "GARCAR_MISSION_PG_CA_SHA256": CA_A_FINGERPRINT,
        "GARCAR_MISSION_PG_CA_SOURCE_DSN": "postgresql://u:secret@db.internal:5432/railway?sslmode=require",
        "GARCAR_MISSION_PG_DSN": f"postgresql://u:secret@db.internal:5432/railway?sslmode=verify-full&sslrootcert={tmp_path}/ca.crt",
    }
    base.update(overrides)
    return base


def test_fingerprint_accepts_colon_and_plain_hex():
    plain = CA_A_FINGERPRINT.replace(":", "").lower()
    assert normalize_fingerprint(CA_A_FINGERPRINT) == plain
    assert fingerprint_of_pem(CA_A) == plain


@pytest.mark.parametrize("bad", ["", "abc", "zz" * 32, CA_A_FINGERPRINT + ":00"])
def test_bad_pins_are_refused(bad):
    with pytest.raises(CaBootstrapError):
        normalize_fingerprint(bad)


def test_matching_ca_is_written_where_the_verify_full_dsn_expects_it(tmp_path):
    out = ensure_ca(env(tmp_path), fetch=lambda dsn: CA_A)
    assert out == tmp_path / "ca.crt"
    assert fingerprint_of_pem(out.read_text()) == normalize_fingerprint(CA_A_FINGERPRINT)


def test_wrong_ca_is_rejected_and_nothing_is_written(tmp_path):
    with pytest.raises(CaBootstrapError, match="ca_fingerprint_mismatch"):
        ensure_ca(env(tmp_path), fetch=lambda dsn: CA_B)
    assert not (tmp_path / "ca.crt").exists()


def test_bundles_and_garbage_are_rejected(tmp_path):
    for pem in (CA_A + CA_B, "", "not a certificate"):
        with pytest.raises(CaBootstrapError):
            ensure_ca(env(tmp_path), fetch=lambda dsn, pem=pem: pem)


def test_existing_matching_file_skips_the_fetch(tmp_path):
    (tmp_path / "ca.crt").write_text(CA_A)
    def boom(dsn):
        raise AssertionError("should not fetch")
    assert ensure_ca(env(tmp_path), fetch=boom) == tmp_path / "ca.crt"


def test_stale_file_is_replaced_by_the_pinned_ca(tmp_path):
    (tmp_path / "ca.crt").write_text(CA_B)
    ensure_ca(env(tmp_path), fetch=lambda dsn: CA_A)
    assert fingerprint_of_pem((tmp_path / "ca.crt").read_text()) == normalize_fingerprint(CA_A_FINGERPRINT)


def test_fetch_errors_never_leak_their_message(tmp_path):
    def leaky(dsn):
        raise RuntimeError("password authentication failed for secret")
    with pytest.raises(CaBootstrapError) as info:
        ensure_ca(env(tmp_path), fetch=leaky)
    assert str(info.value) == "ca_fetch_failed"


@pytest.mark.parametrize("overrides,reason", [
    ({"GARCAR_MISSION_PG_CA_SOURCE_DSN": ""}, "ca_source_and_target_dsn_required"),
    ({"GARCAR_MISSION_PG_CA_SOURCE_DSN": "postgresql://u:p@db.internal/railway?sslmode=disable"}, "source_dsn_must_be_encrypted"),
    ({"GARCAR_MISSION_PG_CA_SOURCE_DSN": "postgresql://u:p@db.internal/railway"}, "source_dsn_must_be_encrypted"),
    ({"GARCAR_MISSION_PG_CA_SOURCE_DSN": "postgresql://u:p@other.internal/railway?sslmode=require"}, "source_and_target_must_be_same_database"),
    ({"GARCAR_MISSION_PG_DSN": "postgresql://u:p@db.internal/railway?sslmode=require&sslrootcert=/tmp/ca.crt"}, "target_dsn_must_be_verify_full_with_sslrootcert"),
    ({"GARCAR_MISSION_PG_DSN": "postgresql://u:p@db.internal/railway?sslmode=verify-full&sslrootcert=ca.crt"}, "sslrootcert_must_be_absolute"),
])
def test_unsafe_settings_fail_closed(tmp_path, overrides, reason):
    with pytest.raises(CaBootstrapError, match=reason):
        plan(env(tmp_path, **overrides))


@pytest.mark.parametrize("source,reason", [
    ("postgresql://u:p@db.internal:5433/railway?sslmode=require", "source_and_target_must_be_same_port"),
    ("postgresql://u:p@db.internal/railway?sslmode=require&hostaddr=192.0.2.1", "ca_endpoint_indirection_not_allowed"),
    ("postgresql://u:p@db.internal/railway?sslmode=require&service=alternate", "ca_endpoint_indirection_not_allowed"),
])
def test_source_endpoint_mismatch_blocks(tmp_path, source, reason):
    with pytest.raises(CaBootstrapError, match=reason):
        plan(env(tmp_path, GARCAR_MISSION_PG_CA_SOURCE_DSN=source))


def test_default_port_matches_explicit_postgres_port(tmp_path):
    source = "postgresql://u:p@db.internal/railway?sslmode=require"
    assert plan(env(tmp_path, GARCAR_MISSION_PG_CA_SOURCE_DSN=source))[1] == source


def test_main_blocks_with_a_visible_message_and_never_execs(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(mission_pg_ca.os, "environ", env(tmp_path, GARCAR_MISSION_PG_CA_SHA256=""))
    monkeypatch.setattr(mission_pg_ca.os, "execvp", lambda *a: pytest.fail("must not exec"))
    assert mission_pg_ca.main(["true"]) == 2
    line = json.loads(capsys.readouterr().out.strip())
    assert line["status"] == "blocked" and line["message"]
    assert "secret" not in json.dumps(line)


def test_main_execs_the_command_after_verification(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(mission_pg_ca.os, "environ", env(tmp_path))
    monkeypatch.setattr(mission_pg_ca, "fetch_ca_pem", lambda dsn: CA_A)
    monkeypatch.setattr(mission_pg_ca.os, "execvp", lambda f, a: calls.append(a))
    monkeypatch.setattr(mission_pg_ca, "ensure_ca", lambda e: ensure_ca(e, fetch=lambda dsn: CA_A))
    mission_pg_ca.main(["python", "-m", "enterprise.mission_entrypoint"])
    assert calls == [["python", "-m", "enterprise.mission_entrypoint"]]
