from __future__ import annotations

import base64
import hashlib
import hmac
import json
from typing import Any
from xml.sax.saxutils import escape, quoteattr

import httpx

from app.config import Settings


def derive_ws_url(base_url: str, path: str = "/ws/conversation-relay") -> str:
    clean = base_url.rstrip("/")
    if clean.startswith("https://"):
        return "wss://" + clean[len("https://") :] + path
    if clean.startswith("http://"):
        return "ws://" + clean[len("http://") :] + path
    return f"wss://{clean}{path}"


def build_conversation_relay_twiml(
    *,
    settings: Settings,
    public_base_url: str,
    caller_from: str = "",
    caller_to: str = "",
    direction: str = "inbound",
    custom_params: dict[str, str] | None = None,
) -> str:
    """Build spec-compliant Twilio <Connect><ConversationRelay ... /></Connect> TwiML."""
    ws_url = derive_ws_url(public_base_url, "/ws/conversation-relay")
    action_url = f"{public_base_url.rstrip('/')}/twiml/action"

    attrs: list[tuple[str, str]] = [
        ("url", ws_url),
        ("welcomeGreeting", settings.twilio_welcome_greeting),
        ("welcomeGreetingInterruptible", "any"),
        ("dtmfDetection", "true"),
        ("interruptible", "any"),
    ]
    if settings.twilio_tts_provider:
        attrs.append(("ttsProvider", settings.twilio_tts_provider))
    if settings.twilio_voice:
        attrs.append(("voice", settings.twilio_voice))
    if settings.twilio_transcription_provider:
        attrs.append(("transcriptionProvider", settings.twilio_transcription_provider))
    if settings.twilio_speech_model:
        attrs.append(("speechModel", settings.twilio_speech_model))

    attr_str = " ".join(f"{k}={quoteattr(v)}" for k, v in attrs)

    params: dict[str, str] = {
        "direction": direction,
        "product": "cubiczan-voicedesk",
    }
    if caller_from:
        params["callerFrom"] = caller_from
    if caller_to:
        params["callerTo"] = caller_to
    if custom_params:
        params.update(custom_params)

    param_lines = "\n".join(
        f"      <Parameter name={quoteattr(k)} value={quoteattr(str(v))} />"
        for k, v in params.items()
    )

    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<Response>\n"
        f"  <Connect action={quoteattr(action_url)}>\n"
        f"    <ConversationRelay {attr_str}>\n"
        f"{param_lines}\n"
        "    </ConversationRelay>\n"
        "  </Connect>\n"
        "</Response>\n"
    )


def build_handoff_action_twiml(
    *,
    handoff_data_raw: str | None,
    escalation_number: str = "",
) -> str:
    """Handle Twilio <Connect action=...> callback after ConversationRelay ends."""
    reason = ""
    if handoff_data_raw:
        try:
            parsed = json.loads(handoff_data_raw)
            reason = str(parsed.get("reason", ""))
        except json.JSONDecodeError:
            reason = handoff_data_raw

    if escalation_number:
        msg = escape("Transferring you to a Cubiczan operations specialist with your full case briefing.")
        return (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            "<Response>\n"
            f"  <Say>{msg}</Say>\n"
            f"  <Dial>{escape(escalation_number)}</Dial>\n"
            "</Response>\n"
        )

    closing = (
        "Your escalation briefing has been logged for our on-call specialist. Goodbye."
        if reason
        else "Thank you for calling Cubiczan VoiceDesk. Goodbye."
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<Response>\n"
        f"  <Say>{escape(closing)}</Say>\n"
        "  <Hangup/>\n"
        "</Response>\n"
    )


def validate_twilio_signature(
    *,
    auth_token: str,
    url: str,
    params: dict[str, str],
    signature: str | None,
) -> bool:
    """Verify X-Twilio-Signature per Twilio's HMAC-SHA1 request signing specification."""
    if not auth_token or not signature:
        return False
    data = url + "".join(f"{k}{params[k]}" for k in sorted(params.keys()))
    digest = hmac.new(auth_token.encode("utf-8"), data.encode("utf-8"), hashlib.sha1).digest()
    expected = base64.b64encode(digest).decode("utf-8")
    return hmac.compare_digest(expected, signature)


async def place_outbound_call(
    *,
    settings: Settings,
    to_number: str,
    public_base_url: str,
    context_note: str = "",
) -> dict[str, Any]:
    """Place an outbound call via Twilio REST API v2010, or return a clear dry-run payload."""
    twiml_url = f"{public_base_url.rstrip('/')}/twiml/inbound?direction=outbound"
    payload = {
        "To": to_number,
        "From": settings.twilio_phone_number or "+10000000000",
        "Url": twiml_url,
        "Method": "POST",
    }
    if not settings.twilio_configured:
        return {
            "mode": "dry_run",
            "status": "not_sent_credentials_unconfigured",
            "message": (
                "Twilio credentials (TWILIO_ACCOUNT_SID, TWILIO_PHONE_NUMBER, and TWILIO_AUTH_TOKEN "
                "or TWILIO_API_KEY + TWILIO_API_SECRET) "
                "are not configured yet. Returning the exact Twilio REST CreateCall payload."
            ),
            "endpoint": "https://api.twilio.com/2010-04-01/Accounts/{AccountSid}/Calls.json",
            "payload": payload,
            "context_note": context_note,
        }

    endpoint = f"https://api.twilio.com/2010-04-01/Accounts/{settings.twilio_account_sid}/Calls.json"
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(
            endpoint,
            auth=settings.twilio_rest_auth,
            data=payload,
        )
        resp.raise_for_status()
        body = resp.json()
        return {
            "mode": "live",
            "status": body.get("status", "queued"),
            "call_sid": body.get("sid"),
            "to": body.get("to"),
            "from": body.get("from"),
            "twiml_url": twiml_url,
        }
