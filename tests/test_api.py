from __future__ import annotations

from fastapi.testclient import TestClient


def test_dashboard_and_rest_endpoints(client: TestClient):
    r_dash = client.get("/")
    assert r_dash.status_code == 200
    assert "Cubiczan VoiceDesk" in r_dash.text
    assert "Judge ConversationRelay Simulator" in r_dash.text

    r_health = client.get("/api/health")
    assert r_health.status_code == 200
    h = r_health.json()
    assert h["status"] == "ok"
    assert h["llm_provider"] == "mock"
    assert h["audit_chain_valid"] is True

    r_out = client.post(
        "/api/calls/outbound",
        json={"to_number": "+14155550199", "context_note": "Unit test dry run"},
    )
    assert r_out.status_code == 200
    out = r_out.json()
    assert out["mode"] == "dry_run"
    assert out["payload"]["To"] == "+14155550199"
    assert out["payload"]["Url"].endswith("/twiml/inbound?direction=outbound")

    r_verify = client.get("/api/audit/verify")
    assert r_verify.status_code == 200
    assert r_verify.json()["valid"] is True
    assert r_verify.json()["total_entries"] == 1
