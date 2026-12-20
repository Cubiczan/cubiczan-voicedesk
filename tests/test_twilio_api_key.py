from __future__ import annotations

import os

import pytest

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


@pytest.fixture(autouse=True)
def _clean_twilio_env(monkeypatch):
    for k in list(os.environ):
        if k.upper().startswith("TWILIO_"):
            monkeypatch.delenv(k, raising=False)


def _settings(tmp_path, **kw):
    return Settings(
        database_path=str(tmp_path / "t.db"),
        public_base_url="https://voicedesk.cubiczan.test",
        llm_provider="mock",
        **kw,
    )


def test_configured_with_api_key(tmp_path):
    s = _settings(
        tmp_path,
        twilio_account_sid="ACtest",
        twilio_api_key="SKtest",
        twilio_api_secret="secret",
        twilio_phone_number="+18037523172",
    )
    assert s.twilio_configured is True
    assert s.twilio_rest_auth == ("SKtest", "secret")
    assert s.twilio_phone_display == "+1 (803) 752-3172"
    with TestClient(create_app(s)) as c:
        h = c.get("/api/health").json()
        assert h["twilio_configured"] is True
        assert h["twilio_phone_number"] == "+18037523172"
        assert h["twilio_auth_mode"] == "api_key"
        assert "Live Twilio Number" in c.get("/").text


def test_configured_with_auth_token(tmp_path):
    s = _settings(
        tmp_path,
        twilio_account_sid="ACtest",
        twilio_auth_token="tok",
        twilio_phone_number="+18037523172",
    )
    assert s.twilio_configured is True
    assert s.twilio_rest_auth == ("ACtest", "tok")


def test_not_configured_without_credentials(tmp_path):
    s = _settings(
        tmp_path,
        twilio_account_sid="ACtest",
        twilio_api_key="SKtest",
        twilio_phone_number="+18037523172",
    )
    assert s.twilio_configured is False
