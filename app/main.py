from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response, WebSocket
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel, Field

from app import __version__
from app.config import Settings, get_settings
from app.db import Database, EventBus
from app.governance import GovernanceEngine
from app.llm import VoiceLLMClient
from app.relay import ConversationRelaySession
from app.tools import ToolExecutor
from app.twilio_utils import (
    build_conversation_relay_twiml,
    build_handoff_action_twiml,
    place_outbound_call,
    validate_twilio_signature,
)

STATIC_DIR = Path(__file__).parent / "static"


class OutboundCallRequest(BaseModel):
    to_number: str = Field(..., min_length=4, description="Destination E.164 phone number, e.g. +14155551234")
    context_note: str = Field(default="", description="Optional briefing context for the call")


def _resolve_public_base_url(request: Request, settings: Settings) -> str:
    if settings.public_base_url:
        return settings.public_base_url.rstrip("/")
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or "localhost:8000"
    return f"{proto}://{host}"


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or get_settings()
    db = Database(cfg.database_path)
    bus = EventBus()
    governance = GovernanceEngine(db, dual_approval_threshold_usd=cfg.governance_dual_approval_threshold_usd)
    tools = ToolExecutor(db, governance, bus)
    llm = VoiceLLMClient(cfg, tools)

    app = FastAPI(
        title="Cubiczan VoiceDesk",
        description="Governed Operations & Finance Voice AI Agent on Twilio ConversationRelay",
        version=__version__,
    )
    app.state.settings = cfg
    app.state.db = db
    app.state.bus = bus
    app.state.governance = governance
    app.state.tools = tools
    app.state.llm = llm

    @app.get("/", response_class=HTMLResponse)
    async def dashboard() -> HTMLResponse:
        html_path = STATIC_DIR / "index.html"
        return HTMLResponse(content=html_path.read_text(encoding="utf-8"))

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        chain = governance.verify_chain()
        return {
            "status": "ok",
            "service": "cubiczan-voicedesk",
            "version": __version__,
            "llm_provider": cfg.llm_provider,
            "twilio_configured": cfg.twilio_configured,
            "twilio_phone_number": cfg.twilio_phone_number or None,
            "twilio_phone_display": cfg.twilio_phone_display or None,
            "twilio_auth_mode": (
                "api_key" if cfg.twilio_api_key_configured else ("auth_token" if cfg.twilio_auth_token else None)
            ),
            "audit_chain_valid": chain["valid"],
            "audit_entries": chain["total_entries"],
        }

    @app.post("/twiml/inbound")
    @app.get("/twiml/inbound")
    async def twiml_inbound(request: Request) -> Response:
        params: dict[str, str] = {}
        if request.method == "POST":
            content_type = request.headers.get("content-type", "")
            if "application/x-www-form-urlencoded" in content_type or "multipart/form-data" in content_type:
                form = await request.form()
                params = {k: str(v) for k, v in form.items()}
        for k, v in request.query_params.items():
            params.setdefault(k, v)

        if cfg.twilio_validate_signature:
            sig = request.headers.get("X-Twilio-Signature")
            full_url = str(request.url)
            if not validate_twilio_signature(
                auth_token=cfg.twilio_auth_token,
                url=full_url,
                params=params,
                signature=sig,
            ):
                raise HTTPException(status_code=403, detail="Invalid X-Twilio-Signature")

        public_base = _resolve_public_base_url(request, cfg)
        xml = build_conversation_relay_twiml(
            settings=cfg,
            public_base_url=public_base,
            caller_from=params.get("From", ""),
            caller_to=params.get("To", ""),
            direction=params.get("direction", "inbound"),
        )
        return Response(content=xml, media_type="application/xml")

    @app.post("/twiml/action")
    async def twiml_action(request: Request) -> Response:
        handoff_raw: str | None = None
        call_sid = ""
        content_type = request.headers.get("content-type", "")
        if "application/x-www-form-urlencoded" in content_type or "multipart/form-data" in content_type:
            form = await request.form()
            handoff_raw = str(form.get("HandoffData")) if form.get("HandoffData") else None
            call_sid = str(form.get("CallSid") or "")
        if call_sid:
            db.add_call_event(
                call_sid,
                "twiml_action",
                "twilio",
                "Received <Connect> action callback",
                metadata={"handoffData": handoff_raw},
            )
        xml = build_handoff_action_twiml(
            handoff_data_raw=handoff_raw,
            escalation_number=cfg.twilio_escalation_number,
        )
        return Response(content=xml, media_type="application/xml")

    @app.post("/api/calls/outbound")
    async def outbound_call(body: OutboundCallRequest, request: Request) -> dict[str, Any]:
        public_base = _resolve_public_base_url(request, cfg)
        result = await place_outbound_call(
            settings=cfg,
            to_number=body.to_number,
            public_base_url=public_base,
            context_note=body.context_note,
        )
        audit = governance.record_audit(
            call_sid=str(result.get("call_sid") or "OUTBOUND_DRY_RUN"),
            action="outbound_call_trigger",
            actor="ops-dashboard",
            policy_verdict="APPROVED",
            rule_id="OPS-OUTBOUND-001",
            payload={"to_number": body.to_number, "mode": result["mode"], "status": result["status"]},
        )
        bus.publish("audit_recorded", audit)
        return result

    @app.websocket("/ws/conversation-relay")
    async def ws_conversation_relay(websocket: WebSocket) -> None:
        session = ConversationRelaySession(
            websocket=websocket,
            db=db,
            governance=governance,
            llm=llm,
            bus=bus,
        )
        await session.run()

    @app.get("/api/calls")
    async def list_calls(limit: int = 50) -> dict[str, Any]:
        calls = db.list_calls(limit=limit)
        return {"count": len(calls), "calls": calls}

    @app.get("/api/tickets")
    async def list_tickets(limit: int = 100) -> dict[str, Any]:
        tickets = db.list_tickets(limit=limit)
        return {"count": len(tickets), "tickets": tickets}

    @app.get("/api/reviews")
    async def list_reviews(limit: int = 100) -> dict[str, Any]:
        reviews = db.list_ops_reviews(limit=limit)
        return {"count": len(reviews), "reviews": reviews}

    @app.get("/api/audit")
    async def list_audit(limit: int = 100) -> dict[str, Any]:
        entries = governance.list_audit(limit=limit)
        return {"count": len(entries), "entries": entries}

    @app.get("/api/audit/verify")
    async def verify_audit() -> dict[str, Any]:
        return governance.verify_chain()

    @app.get("/api/events")
    async def sse_events(request: Request) -> StreamingResponse:
        queue = bus.subscribe()

        async def event_stream():
            try:
                yield f"data: {json.dumps({'event': 'connected'})}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        item = await asyncio.wait_for(queue.get(), timeout=15.0)
                        yield f"data: {json.dumps(item)}\n\n"
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
            finally:
                bus.unsubscribe(queue)

        return StreamingResponse(event_stream(), media_type="text/event-stream")

    return app


app = create_app()
