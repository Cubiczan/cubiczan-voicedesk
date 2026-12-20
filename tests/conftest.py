from __future__ import annotations

from pathlib import Path
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


@pytest.fixture()
def app_instance(tmp_path: Path):
    db_file = tmp_path / "test_voicedesk.db"
    settings = Settings(
        database_path=str(db_file),
        public_base_url="https://voicedesk.cubiczan.test",
        llm_provider="mock",
        twilio_validate_signature=False,
    )
    return create_app(settings)


@pytest.fixture()
def client(app_instance):
    with TestClient(app_instance) as c:
        yield c
