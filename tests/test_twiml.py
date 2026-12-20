from __future__ import annotations

import base64
import hashlib
import hmac
import xml.etree.ElementTree as ET
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def test_inbound_twiml_structure_and_attributes(client: TestClient):
    resp = client.post(
        "/twiml/inbound",
        data={"From": "+14155550101", "To": "+18005550199", "CallSid": "CA123"},
    )
    assert resp.status_code == 200
    assert "application/xml" in resp.headers["content-type"]

    root = ET.fromstring(resp.text)
    assert root.tag == "Response"
    connect = root.find("Connect")
    assert connect is not None
    assert connect.attrib["action"] == "https://voicedesk.cubiczan.test/twiml/action"

    relay = connect.find("ConversationRelay")
    assert relay is not None
    assert relay.attrib["url"] == "wss://voicedesk.cubiczan.test/ws/conversation-relay"
    assert relay.attrib["dtmfDetection"] == "true"
    assert relay.attrib["interruptible"] == "any"
    assert relay.attrib["welcomeGreetingInterruptible"] == "any"
    assert "Cubiczan VoiceDesk" in relay.attrib["welcomeGreeting"]

    params = {p.attrib["name"]: p.attrib["value"] for p in relay.findall("Parameter")}
    assert params["callerFrom"] == "+14155550101"
    assert params["callerTo"] == "+18005550199"
    assert params["direction"] == "inbound"
    assert params["product"] == "cubiczan-voicedesk"


def test_twilio_signature_validation_enforced(tmp_path: Path):
    auth_token = "test_secret_token_12345"
    settings = Settings(
        database_path=str(tmp_path / "sig.db"),
        public_base_url="https://voicedesk.cubiczan.test",
        twilio_auth_token=auth_token,
        twilio_validate_signature=True,
    )
    app = create_app(settings)
    with TestClient(app) as c:
        # Missing signature -> 403
        r_bad = c.post("/twiml/inbound", data={"From": "+14155550101"})
        assert r_bad.status_code == 403

        # Valid Twilio HMAC-SHA1 signature -> 200
        url = "http://testserver/twiml/inbound"
        form_data = {"CallSid": "CA999", "From": "+14155550101"}
        signing_str = url + "".join(f"{k}{form_data[k]}" for k in sorted(form_data.keys()))
        sig = base64.b64encode(
            hmac.new(auth_token.encode(), signing_str.encode(), hashlib.sha1).digest()
        ).decode()
        r_ok = c.post("/twiml/inbound", data=form_data, headers={"X-Twilio-Signature": sig})
        assert r_ok.status_code == 200
        assert "<ConversationRelay" in r_ok.text


def test_twiml_action_handoff_and_warm_transfer(tmp_path: Path):
    settings = Settings(
        database_path=str(tmp_path / "action.db"),
        twilio_escalation_number="+18005559999",
    )
    app = create_app(settings)
    with TestClient(app) as c:
        resp = c.post(
            "/twiml/action",
            data={"CallSid": "CA777", "HandoffData": '{"reason": "VP Finance escalation"}'},
        )
        assert resp.status_code == 200
        root = ET.fromstring(resp.text)
        dial = root.find("Dial")
        assert dial is not None
        assert dial.text == "+18005559999"
