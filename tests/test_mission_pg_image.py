"""Enforce opt-in container dependency without changing the default image."""
from pathlib import Path


def test_enterprise_postgres_image_is_build_opt_in():
    path=Path(__file__).resolve().parents[1] / 'Dockerfile.enterprise'
    source=path.read_text()
    assert 'ARG ENABLE_MISSION_POSTGRES=false' in source
    assert 'requirements.mission-postgres.txt' in source
    assert 'if [ "$ENABLE_MISSION_POSTGRES" = "true" ]' in source
    assert 'elif [ "$ENABLE_MISSION_POSTGRES" != "false" ]' in source
    assert 'CMD ["python", "-m", "enterprise.mission_entrypoint"]' in source
    from enterprise.mission_entrypoint import command
    assert command({})[:2] == ["uvicorn", "enterprise.api:app"]
