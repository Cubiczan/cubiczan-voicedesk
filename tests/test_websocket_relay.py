from __future__ import annotations

import json
from fastapi.testclient import TestClient


def _collect_turn_tokens(ws) -> tuple[str, list[dict]]:
    tokens: list[str] = []
    frames: list[dict] = []
    while True:
        msg = ws.receive_json()
        frames.append(msg)
        if msg["type"] == "text":
            tokens.append(msg["token"])
            if msg.get("last") is True:
                break
        elif msg["type"] == "end":
            break
    return "".join(tokens), frames


def test_full_conversation_relay_lifecycle(client: TestClient):
    with client.websocket_connect("/ws/conversation-relay") as ws:
        # 1. Twilio setup frame
        ws.send_json(
            {
                "type": "setup",
                "sessionId": "VX_TEST_001",
                "callSid": "CA_TEST_001",
                "from": "+14155550111",
                "to": "+18005550199",
                "direction": "inbound",
                "customParameters": {"product": "cubiczan-voicedesk"},
            }
        )

        # 2. Partial prompt (last: false) followed by final prompt (last: true)
        ws.send_json(
            {
                "type": "prompt",
                "voicePrompt": "Critical mine equipment fault",
                "lang": "en-US",
                "last": False,
            }
        )
        ws.send_json(
            {
                "type": "prompt",
                "voicePrompt": "at Atacama Sector 4 crusher, line stopped.",
                "lang": "en-US",
                "last": True,
            }
        )
        reply1, frames1 = _collect_turn_tokens(ws)
        assert "DISP-1001" in reply1
        assert "1-hour SLA" in reply1
        assert len(frames1) >= 2  # streamed in multiple token chunks
        assert frames1[-1]["last"] is True

        # 3. Invoice governance prompt (> $25K -> REQUIRES_DUAL_SIGNOFF)
        ws.send_json(
            {
                "type": "prompt",
                "voicePrompt": "Please approve wire INV-7788 for $48,000 to Nordic Cobalt Refining.",
                "lang": "en-US",
                "last": True,
            }
        )
        reply2, _ = _collect_turn_tokens(ws)
        assert "dual sign-off" in reply2.lower()
        assert "INV-7788" in reply2

        # 4. Barge-in interrupt frame
        ws.send_json(
            {
                "type": "interrupt",
                "utteranceUntilInterrupt": "Invoice INV-7788 for $48,000",
                "durationUntilInterruptMs": 460,
            }
        )

        # 5. DTMF menu shortcut (digit 2)
        ws.send_json({"type": "dtmf", "digit": "2"})
        reply3, _ = _collect_turn_tokens(ws)
        assert "invoice" in reply3.lower()

        # 6. Error frame resilience (should not drop session)
        ws.send_json({"type": "error", "description": "Simulated Twilio warning 64107"})

        # 7. DTMF 0 -> escalate to human & emit end frame with handoffData
        ws.send_json({"type": "dtmf", "digit": "0"})
        reply4, _ = _collect_turn_tokens(ws)
        assert "specialist" in reply4.lower()
        end_frame = ws.receive_json()
        assert end_frame["type"] == "end"
        handoff = json.loads(end_frame["handoffData"])
        assert handoff["action"] == "warm_transfer"

    # Verify persistence & audit chain via REST API
    calls = client.get("/api/calls").json()
    assert calls["count"] == 1
    call = calls["calls"][0]
    assert call["call_sid"] == "CA_TEST_001"
    assert call["barge_in_count"] == 1
    assert any(e["event_type"] == "interrupt" for e in call["events"])

    tickets = client.get("/api/tickets").json()
    assert tickets["count"] == 1
    assert tickets["tickets"][0]["ticket_id"] == "DISP-1001"
    assert tickets["tickets"][0]["severity"] == "CRITICAL"

    verify = client.get("/api/audit/verify").json()
    assert verify["valid"] is True
    assert verify["total_entries"] >= 4
