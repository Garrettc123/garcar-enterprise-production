"""Do not treat worker (no HTTP listener) as another API replica."""
import pytest

from enterprise import mission_container_health as health


def test_worker_healthcheck_without_http(monkeypatch):
    monkeypatch.setenv("GARCAR_MISSION_SERVICE_ROLE","worker")
    monkeypatch.setattr(health.urllib.request,"urlopen",lambda *_args,**_kw: pytest.fail("worker must not HTTP probe"))
    assert health.main()==0


def test_unknown_role_rejected(monkeypatch):
    monkeypatch.setenv("GARCAR_MISSION_SERVICE_ROLE","unknown")
    assert health.main()==1


def test_api_http_liveness(monkeypatch):
    monkeypatch.setenv("GARCAR_MISSION_SERVICE_ROLE","api")
    class Response:
        status=200
        def __enter__(self):return self
        def __exit__(self,*args):return False
    monkeypatch.setattr(health.urllib.request,"urlopen",lambda *_args,**_kw:Response())
    assert health.main()==0


def test_api_http_failure(monkeypatch):
    monkeypatch.setenv("GARCAR_MISSION_SERVICE_ROLE","api")
    def offline(*_args,**_kw):raise OSError("offline")
    monkeypatch.setattr(health.urllib.request,"urlopen",offline)
    assert health.main()==1
