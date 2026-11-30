"""Release safety: staging worker cannot accidentally start as a public API."""
from __future__ import annotations
import os
import sys

import pytest

from enterprise.mission_entrypoint import command, InvalidEntrypoint, main
from enterprise.mission_autonomy import ACK, AUTONOMY_MODE
from enterprise.mission_backend import POSTGRES_ACK


def worker_env():
    return {
        "GARCAR_MISSION_SERVICE_ROLE": "worker",
        "GARCAR_MISSION_AUTONOMY_MODE": AUTONOMY_MODE,
        "GARCAR_MISSION_WORKER_ACK": ACK,
        "GARCAR_MISSION_BACKEND": "postgres",
        "GARCAR_MISSION_POSTGRES_ACK": POSTGRES_ACK,
        "GARCAR_MISSION_PG_DSN": "postgresql://secret_should_not_be_logged@example.invalid/mission",
        "GARCAR_MISSION_TENANTS": "garcar",
        "GARCAR_MISSION_WORKER_ID": "staging-worker-001",
        "GARCAR_MISSION_WORKER_INPUT_DIR": "/private/inputs",
        "GARCAR_MISSION_WORKER_OUTPUT_DIR": "/private/outputs",
    }


def test_api_default_remains_unchanged():
    argv=command({})
    assert argv[:2] == ["uvicorn", "enterprise.api:app"]
    assert "--no-access-log" in argv and "--no-proxy-headers" in argv
    assert "mission_autonomy" not in str(argv)


def test_worker_command_is_finite_and_argument_quoted():
    env=worker_env()
    argv=command(env)
    assert argv[:3]==[sys.executable,"-m","enterprise.mission_autonomy"]
    assert argv[argv.index("--max-cycles")+1] == "1"
    assert argv[argv.index("--limit")+1] == "10"
    assert argv[argv.index("--tenant")+1] == "garcar"
    assert argv[argv.index("--ack")+1] == ACK
    assert env["GARCAR_MISSION_PG_DSN"] not in str(argv)
    assert all(";" not in x for x in argv)


def test_worker_allows_bounded_schedule():
    env=worker_env() | {"GARCAR_MISSION_WORKER_MAX_CYCLES":"12",
                         "GARCAR_MISSION_WORKER_INTERVAL_SECONDS":"300",
                         "GARCAR_MISSION_WORKER_LIMIT":"20"}
    argv=command(env)
    assert argv[argv.index("--max-cycles")+1]=="12"
    assert argv[argv.index("--interval-seconds")+1]=="300"
    assert argv[argv.index("--limit")+1]=="20"


@pytest.mark.parametrize("remove",[
    "GARCAR_MISSION_AUTONOMY_MODE", "GARCAR_MISSION_WORKER_ACK",
    "GARCAR_MISSION_BACKEND", "GARCAR_MISSION_POSTGRES_ACK",
    "GARCAR_MISSION_PG_DSN", "GARCAR_MISSION_TENANTS",
    "GARCAR_MISSION_WORKER_ID", "GARCAR_MISSION_WORKER_INPUT_DIR",
    "GARCAR_MISSION_WORKER_OUTPUT_DIR",
])
def test_missing_worker_gate_denied(remove):
    env=worker_env(); del env[remove]
    with pytest.raises(InvalidEntrypoint): command(env)


@pytest.mark.parametrize("field,value",[
    ("GARCAR_MISSION_BACKEND","sqlite"),
    ("GARCAR_MISSION_AUTONOMY_MODE","live"),
    ("GARCAR_MISSION_WORKER_ID","x;python -c 'print(1)'"),
    ("GARCAR_MISSION_WORKER_ID","a"),
    ("GARCAR_MISSION_TENANTS","garcar,other"),
    ("GARCAR_MISSION_WORKER_INPUT_DIR","/tmp/unrestricted"),
    ("GARCAR_MISSION_WORKER_OUTPUT_DIR","relative/out"),
    ("GARCAR_MISSION_WORKER_INPUT_DIR","/private/../etc/"),
    ("GARCAR_MISSION_WORKER_OUTPUT_DIR","/private/inputs"),
    ("GARCAR_MISSION_WORKER_MAX_CYCLES","0"),
    ("GARCAR_MISSION_WORKER_MAX_CYCLES","13"),
    ("GARCAR_MISSION_WORKER_MAX_CYCLES","5;evil"),
    ("GARCAR_MISSION_WORKER_INTERVAL_SECONDS","59"),
    ("GARCAR_MISSION_WORKER_LIMIT","21"),
])
def test_unsafe_worker_config_denied(field,value):
    env=worker_env();env[field]=value
    with pytest.raises(InvalidEntrypoint):command(env)


def test_explicit_unknown_role_and_conflicting_api_settings_denied():
    with pytest.raises(InvalidEntrypoint):command({"GARCAR_MISSION_SERVICE_ROLE":"all"})
    with pytest.raises(InvalidEntrypoint):command({"GARCAR_MISSION_SERVICE_ROLE":"api", "GARCAR_MISSION_WORKER_ACK":ACK})


def test_cli_does_not_exec_on_invalid_configuration(monkeypatch,capsys):
    monkeypatch.setenv("GARCAR_MISSION_SERVICE_ROLE","worker")
    monkeypatch.delenv("GARCAR_MISSION_WORKER_ACK",raising=False)
    monkeypatch.setattr(os,"execvp",lambda *_: pytest.fail("exec must not run"))
    assert main() == 2
    output=capsys.readouterr().out
    assert "service_role_configuration_invalid" in output
    assert "postgresql://" not in output


def test_cli_execs_only_valid_argv(monkeypatch):
    class Replaced(Exception): pass
    env=worker_env()
    for key,value in env.items():monkeypatch.setenv(key,value)
    args=[]
    def substitute(executable,argv):
        args.extend([executable,argv]);raise Replaced
    monkeypatch.setattr(os,"execvp",substitute)
    with pytest.raises(Replaced):main()
    assert args[1][:3] == [sys.executable,"-m","enterprise.mission_autonomy"]
