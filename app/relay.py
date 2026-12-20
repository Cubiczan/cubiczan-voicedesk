from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

from fastapi import WebSocket, WebSocketDisconnect

from app.db import Database, EventBus
from app.governance import GovernanceEngine
from app.llm import VoiceLLMClient

DTMF_SHORTCUTS: dict[str, tuple[str, str]] = {
    "1": (
        "field_dispatch",
        "Field incident dispatch selected. Tell me the site or shipment ID, what happened, and how urgent it is.",
    ),
    "2": (
        "invoice_governance",
        "Invoice governance check selected. Give me the invoice number, vendor name, and dollar amount.",
    ),
    "3": (
        "ops_review",
        "Operations review scheduling selected. Tell me the review topic and your preferred time window.",
    ),
    "0": (
        "human_escalation",
        "Connecting you to a human operations specialist now.",
    ),
}


class ConversationRelaySession:
    """Handles one live Twilio ConversationRelay WebSocket lifecycle with barge-in support."""

    def __init__(
        self,
        websocket: WebSocket,
        db: Database,
        governance: GovernanceEngine,
        llm: VoiceLLMClient,
        bus: EventBus,
    ) -> None:
        self.ws = websocket
        self.db = db
        self.governance = governance
        self.llm = llm
        self.bus = bus

        self.call_sid: str = f"CA_SIM_{uuid.uuid4().hex[:12]}"
        self.session_id: str = f"VX_SIM_{uuid.uuid4().hex[:12]}"
        self.messages: list[dict[str, str]] = []
        self.partial_prompt_buffer: list[str] = []
        self._stream_task: asyncio.Task[None] | None = None
        self._send_lock = asyncio.Lock()
        self._closed = False

    async def send_json(self, payload: dict[str, Any]) -> None:
        async with self._send_lock:
            if not self._closed:
                await self.ws.send_json(payload)

    async def send_text_stream(
        self,
        text: str,
        *,
        should_end: bool = False,
        handoff_data: dict[str, Any] | None = None,
    ) -> None:
        chunks = [c async for c in self.llm.stream_chunks(text, delay_ms=10)]
        if not chunks:
            return
        try:
            for idx, token in enumerate(chunks):
                is_last = idx == len(chunks) - 1
                await self.send_json(
                    {
                        "type": "text",
                        "token": token,
                        "last": is_last,
                    }
                )
            self.messages.append({"role": "assistant", "content": text})
            ev = self.db.add_call_event(self.call_sid, "assistant_text", "agent", text)
            self.bus.publish("call_event", ev)

            if should_end:
                handoff_str = json.dumps(handoff_data or {"reason": "session_complete"})
                await self.send_json({"type": "end", "handoffData": handoff_str})
                self.db.update_call(self.call_sid, status="completed", handoff=handoff_data, ended=True)
                self.bus.publish("call_ended", {"call_sid": self.call_sid, "handoff": handoff_data})
        except asyncio.CancelledError:
            # Gracefully aborted due to caller barge-in interrupt
            return

    async def _cancel_inflight_stream(self) -> None:
        if self._stream_task and not self._stream_task.done():
            self._stream_task.cancel()
            try:
                await self._stream_task
            except asyncio.CancelledError:
                pass
        self._stream_task = None

    async def run(self) -> None:
        await self.ws.accept()
        try:
            while True:
                raw = await self.ws.receive_text()
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    await self.send_json(
                        {"type": "text", "token": "I received an unreadable signal.", "last": True}
                    )
                    continue

                msg_type = msg.get("type")
                if msg_type == "setup":
                    await self._handle_setup(msg)
                elif msg_type == "prompt":
                    await self._handle_prompt(msg)
                elif msg_type == "interrupt":
                    await self._handle_interrupt(msg)
                elif msg_type == "dtmf":
                    await self._handle_dtmf(msg)
                elif msg_type == "error":
                    await self._handle_error(msg)
                elif msg_type == "info":
                    ev = self.db.add_call_event(
                        self.call_sid,
                        "info",
                        "twilio",
                        str(msg.get("name", "info")),
                        metadata=msg,
                    )
                    self.bus.publish("call_event", ev)
        except WebSocketDisconnect:
            pass
        finally:
            self._closed = True
            await self._cancel_inflight_stream()
            self.db.update_call(self.call_sid, status="completed", ended=True)

    async def _handle_setup(self, msg: dict[str, Any]) -> None:
        self.call_sid = str(msg.get("callSid") or self.call_sid)
        self.session_id = str(msg.get("sessionId") or self.session_id)
        call = self.db.upsert_call(
            call_sid=self.call_sid,
            session_id=self.session_id,
            caller_from=str(msg.get("from", "")),
            caller_to=str(msg.get("to", "")),
            direction=str(msg.get("direction", "inbound")),
            status="in-progress",
        )
        ev = self.db.add_call_event(
            self.call_sid,
            "setup",
            "twilio",
            f"Session {self.session_id} connected ({call['caller_from']} -> {call['caller_to']})",
            metadata={"customParameters": msg.get("customParameters") or {}},
        )
        audit = self.governance.record_audit(
            call_sid=self.call_sid,
            action="session_setup",
            actor="twilio-conversation-relay",
            policy_verdict="APPROVED",
            rule_id="SYS-SESSION-001",
            payload={"session_id": self.session_id, "from": call["caller_from"], "to": call["caller_to"]},
        )
        self.bus.publish("call_started", call)
        self.bus.publish("call_event", ev)
        self.bus.publish("audit_recorded", audit)

    async def _handle_prompt(self, msg: dict[str, Any]) -> None:
        voice_prompt = str(msg.get("voicePrompt") or "").strip()
        is_last = bool(msg.get("last", True))
        lang = str(msg.get("lang", "en-US"))

        if voice_prompt:
            self.partial_prompt_buffer.append(voice_prompt)
        if not is_last:
            return

        full_utterance = " ".join(self.partial_prompt_buffer).strip()
        self.partial_prompt_buffer.clear()
        if not full_utterance:
            return

        await self._cancel_inflight_stream()
        self.messages.append({"role": "user", "content": full_utterance})
        ev = self.db.add_call_event(
            self.call_sid,
            "prompt",
            "caller",
            full_utterance,
            metadata={"lang": lang},
        )
        self.bus.publish("call_event", ev)

        result = await self.llm.generate_turn(self.call_sid, self.messages, full_utterance)
        self._stream_task = asyncio.create_task(
            self.send_text_stream(
                result.text,
                should_end=result.should_end_session,
                handoff_data=result.handoff_data,
            )
        )
        # Wait for stream completion only if it finishes quickly or gets cancelled by next message;
        # we yield control back to receive loop so interrupts can preempt immediately!
        await asyncio.sleep(0)

    async def _handle_interrupt(self, msg: dict[str, Any]) -> None:
        await self._cancel_inflight_stream()
        utterance_until = str(msg.get("utteranceUntilInterrupt") or "")
        duration_ms = int(msg.get("durationUntilInterruptMs") or 0)

        # Keep conversation history accurate to what the caller actually heard
        if self.messages and self.messages[-1]["role"] == "assistant" and utterance_until:
            self.messages[-1]["content"] = utterance_until + " [interrupted]"
        elif utterance_until:
            self.messages.append({"role": "assistant", "content": utterance_until + " [interrupted]"})

        self.db.update_call(self.call_sid, increment_barge_in=True)
        ev = self.db.add_call_event(
            self.call_sid,
            "interrupt",
            "caller",
            f"Caller barged in after {duration_ms}ms: '{utterance_until}'",
            metadata={
                "utteranceUntilInterrupt": utterance_until,
                "durationUntilInterruptMs": duration_ms,
            },
        )
        self.bus.publish("barge_in", {"call_sid": self.call_sid, "event": ev})

    async def _handle_dtmf(self, msg: dict[str, Any]) -> None:
        digit = str(msg.get("digit") or "").strip()
        await self._cancel_inflight_stream()
        ev = self.db.add_call_event(
            self.call_sid,
            "dtmf",
            "caller",
            f"DTMF key pressed: {digit}",
            metadata={"digit": digit},
        )
        self.bus.publish("call_event", ev)

        if digit == "0":
            res = self.llm.tools.execute(
                self.call_sid,
                "escalate_to_human",
                {
                    "reason": "Caller pressed 0 for immediate human specialist escalation",
                    "priority": "HIGH",
                    "summary": "DTMF 0 immediate transfer request",
                },
            )
            self._stream_task = asyncio.create_task(
                self.send_text_stream(
                    DTMF_SHORTCUTS["0"][1],
                    should_end=True,
                    handoff_data=res["handoff"],
                )
            )
            await asyncio.sleep(0)
            return

        if digit in DTMF_SHORTCUTS:
            intent, prompt_reply = DTMF_SHORTCUTS[digit]
            self.db.update_call(self.call_sid, intent=intent)
            self._stream_task = asyncio.create_task(self.send_text_stream(prompt_reply))
            await asyncio.sleep(0)
            return

        self._stream_task = asyncio.create_task(
            self.send_text_stream(f"Received keypad digit {digit}. Press 1 for dispatch, 2 for invoice check, 3 for ops review, or 0 for a specialist.")
        )
        await asyncio.sleep(0)

    async def _handle_error(self, msg: dict[str, Any]) -> None:
        desc = str(msg.get("description") or "Unknown ConversationRelay error")
        ev = self.db.add_call_event(self.call_sid, "error", "twilio", desc, metadata=msg)
        audit = self.governance.record_audit(
            call_sid=self.call_sid,
            action="twilio_error",
            actor="twilio-conversation-relay",
            policy_verdict="BLOCKED_POLICY",
            rule_id="SYS-ERROR-001",
            payload={"description": desc},
        )
        self.bus.publish("call_event", ev)
        self.bus.publish("audit_recorded", audit)
