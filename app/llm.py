from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

import httpx

from app.config import Settings
from app.tools import TOOL_DEFINITIONS, ToolExecutor

SYSTEM_PROMPT = """You are Cubiczan VoiceDesk, a governed Operations & Finance Voice AI Agent for regulated corporate finance, supply chain, and critical minerals teams.
Keep every spoken response concise, clear, and natural for phone audio (2 to 4 short sentences, no markdown bullets or asterisks).
Always invoke the deterministic tools for:
1) Field/supply-chain/equipment/customs incidents -> create_dispatch_ticket
2) AP invoice, wire, or vendor approval checks -> check_invoice_approval
3) Booking or rescheduling operations reviews -> schedule_ops_review
4) Transferring to a human specialist -> escalate_to_human
Never fabricate approvals or override a BLOCKED_POLICY or REQUIRES_DUAL_SIGNOFF verdict. Always state the ticket ID, policy verdict, and audit reference number concisely."""


@dataclass
class AgentTurnResult:
    text: str
    tool_results: list[dict[str, Any]] = field(default_factory=list)
    should_end_session: bool = False
    handoff_data: dict[str, Any] | None = None


def chunk_for_voice(text: str, words_per_chunk: int = 4) -> list[str]:
    """Split text into natural space-preserving token chunks for ConversationRelay TTS streaming."""
    words = text.strip().split(" ")
    if not words or words == [""]:
        return []
    chunks: list[str] = []
    for i in range(0, len(words), words_per_chunk):
        piece = " ".join(words[i : i + words_per_chunk])
        if i + words_per_chunk < len(words):
            piece += " "
        chunks.append(piece)
    return chunks


class VoiceLLMClient:
    """Pluggable async LLM backend supporting mock, OpenAI-compatible, Anthropic, and Gemini."""

    def __init__(self, settings: Settings, tools: ToolExecutor) -> None:
        self.settings = settings
        self.tools = tools

    async def generate_turn(
        self,
        call_sid: str,
        messages: list[dict[str, str]],
        user_utterance: str,
    ) -> AgentTurnResult:
        provider = (self.settings.llm_provider or "mock").lower().strip()
        if provider == "openai" and self.settings.openai_api_key:
            try:
                return await self._call_openai_compatible(call_sid, messages)
            except Exception:
                return self._run_deterministic_mock(call_sid, user_utterance)
        if provider == "anthropic" and self.settings.anthropic_api_key:
            try:
                return await self._call_anthropic(call_sid, messages)
            except Exception:
                return self._run_deterministic_mock(call_sid, user_utterance)
        if provider == "gemini" and self.settings.gemini_api_key:
            try:
                return await self._call_gemini(call_sid, messages)
            except Exception:
                return self._run_deterministic_mock(call_sid, user_utterance)
        return self._run_deterministic_mock(call_sid, user_utterance)

    async def stream_chunks(self, text: str, delay_ms: int = 12) -> AsyncIterator[str]:
        for chunk in chunk_for_voice(text):
            yield chunk
            if delay_ms > 0:
                await asyncio.sleep(delay_ms / 1000.0)

    def _run_deterministic_mock(self, call_sid: str, utterance: str) -> AgentTurnResult:
        low = utterance.lower()
        tool_results: list[dict[str, Any]] = []

        # 1. Human escalation / warm transfer intent
        if any(k in low for k in ["human", "specialist", "agent", "escalat", "transfer", "operator", "representative"]):
            res = self.tools.execute(
                call_sid,
                "escalate_to_human",
                {
                    "reason": "Caller requested escalation to a human operations specialist",
                    "priority": "HIGH",
                    "summary": utterance[:220],
                },
            )
            tool_results.append(res)
            reply = (
                f"I have logged your escalation under audit entry {res['audit_seq']} and prepared a warm-transfer "
                "briefing for our on-call specialist. Connecting you now."
            )
            return AgentTurnResult(
                text=reply,
                tool_results=tool_results,
                should_end_session=True,
                handoff_data=res["handoff"],
            )

        # 2. Invoice / AP / wire compliance check intent
        if any(k in low for k in ["invoice", "wire", "payment", "ap ", "approve", "approval", "vendor", "sanction", "$", "dollar"]):
            amount = self._extract_amount(utterance)
            invoice_id = self._extract_invoice_id(utterance)
            vendor = self._extract_vendor(utterance)
            approvers = 2 if ("two approver" in low or "dual sign" in low or "controller and vp" in low) else 1
            res = self.tools.execute(
                call_sid,
                "check_invoice_approval",
                {
                    "invoice_id": invoice_id,
                    "vendor": vendor,
                    "amount_usd": amount,
                    "approver_count": approvers,
                },
            )
            tool_results.append(res)
            verdict = res["policy"]["verdict"]
            rule_id = res["policy"]["rule_id"]
            if verdict == "APPROVED":
                reply = (
                    f"Invoice {invoice_id} for ${amount:,.0f} to {vendor} is approved under policy rule {rule_id}. "
                    f"This decision is sealed in audit entry {res['audit_seq']}. Is there anything else I can verify?"
                )
            elif verdict == "REQUIRES_DUAL_SIGNOFF":
                reply = (
                    f"Invoice {invoice_id} for ${amount:,.0f} to {vendor} requires dual sign-off under policy rule {rule_id} "
                    f"because it exceeds the ${self.settings.governance_dual_approval_threshold_usd:,.0f} threshold. "
                    f"I placed it on treasury hold in audit entry {res['audit_seq']}. Would you like me to escalate to VP Finance?"
                )
            else:
                reply = (
                    f"Policy alert: invoice {invoice_id} to {vendor} is blocked under rule {rule_id}. "
                    f"{res['policy']['reason']} Logged in audit entry {res['audit_seq']}."
                )
            return AgentTurnResult(text=reply, tool_results=tool_results)

        # 3. Operations review scheduling intent
        if any(k in low for k in ["schedule", "book", "reschedule", "meeting", "review", "calendar", "tomorrow", "friday", "monday"]):
            time_match = re.search(
                r"(tomorrow|today|monday|tuesday|wednesday|thursday|friday|next week)[^.,;]*",
                utterance,
                flags=re.IGNORECASE,
            )
            requested_time = time_match.group(0).strip() if time_match else "Tomorrow at 10:00 AM ET"
            res = self.tools.execute(
                call_sid,
                "schedule_ops_review",
                {
                    "topic": utterance[:120],
                    "requested_time": requested_time,
                    "participant_email": self._extract_email(utterance),
                },
            )
            tool_results.append(res)
            rev_id = res["review"]["review_id"] if res.get("review") else "PENDING"
            reply = (
                f"Done. I scheduled operations review {rev_id} for {requested_time} and recorded it in "
                f"audit entry {res['audit_seq']}. Can I help with a dispatch ticket or invoice check?"
            )
            return AgentTurnResult(text=reply, tool_results=tool_results)

        # 4. Field / supply-chain / mine / customs incident dispatch intent
        if any(k in low for k in ["dispatch", "incident", "delay", "shipment", "mine", "equipment", "fault", "customs", "hold", "outage", "broken", "truck", "port"]):
            category = "supply_chain"
            if any(k in low for k in ["mine", "equipment", "crusher", "generator", "fault", "rig"]):
                category = "mine_equipment"
            elif "customs" in low or "port" in low:
                category = "customs_hold"
            elif "safety" in low:
                category = "safety"

            severity = "HIGH"
            if any(k in low for k in ["critical", "urgent", "emergency", "p1", "stopped", "shutdown"]):
                severity = "CRITICAL"
            elif any(k in low for k in ["minor", "low", "p4"]):
                severity = "LOW"

            site = self._extract_site(utterance)
            res = self.tools.execute(
                call_sid,
                "create_dispatch_ticket",
                {
                    "category": category,
                    "site_or_shipment": site,
                    "severity": severity,
                    "summary": utterance[:220],
                },
            )
            tool_results.append(res)
            t = res["ticket"]
            reply = (
                f"Dispatch ticket {t['ticket_id']} is now open for {t['site_or_shipment']} with {t['severity']} severity "
                f"and a {t['sla_hours']}-hour SLA. Audit entry {res['audit_seq']} is sealed. "
                "Do you need to check an invoice or escalate to the Duty Officer?"
            )
            return AgentTurnResult(text=reply, tool_results=tool_results)

        # 5. Helpful guided fallback
        return AgentTurnResult(
            text=(
                "I am Cubiczan VoiceDesk. I can open a field or supply-chain dispatch ticket, "
                "run a governed AP invoice approval check, schedule an operations review, "
                "or warm-transfer you to a human specialist. What do you need handled?"
            )
        )

    @staticmethod
    def _extract_amount(text: str) -> float:
        m = re.search(r"\$\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*(k|thousand|m|million)?", text, flags=re.IGNORECASE)
        if not m:
            m = re.search(r"\b([0-9][0-9,]*(?:\.[0-9]+)?)\s*(dollars?|usd|k|thousand|m|million)\b", text, flags=re.IGNORECASE)
        if not m:
            return 12500.0
        val = float(m.group(1).replace(",", ""))
        unit = (m.group(2) or "").lower()
        if unit in {"k", "thousand"}:
            val *= 1000.0
        elif unit in {"m", "million"}:
            val *= 1_000_000.0
        return val

    @staticmethod
    def _extract_invoice_id(text: str) -> str:
        m = re.search(r"\b((?:INV|WIRE)(?:[-#][A-Z0-9]{2,12}|[0-9]{2,12}))\b", text, flags=re.IGNORECASE)
        if m:
            return m.group(1).upper().replace("#", "-")
        num = re.search(r"invoice\s*(?:number|#|id)?\s*([0-9]{3,8})", text, flags=re.IGNORECASE)
        if num:
            return f"INV-{num.group(1)}"
        return "INV-4821"

    @staticmethod
    def _extract_vendor(text: str) -> str:
        low = text.lower()
        known = [
            ("ural opaque metals", "Ural Opaque Metals"),
            ("ural-opaque-metals", "Ural Opaque Metals"),
            ("redstar offshore logistics", "RedStar Offshore Logistics"),
            ("blacksea shell trading", "BlackSea Shell Trading"),
            ("sanctioned demo corp", "Sanctioned Demo Corp"),
            ("atacama lithium logistics", "Atacama Lithium Logistics"),
            ("nordic cobalt refining", "Nordic Cobalt Refining"),
            ("pacific freight customs", "Pacific Freight Customs"),
            ("sonora mining equipment", "Sonora Mining Equipment"),
            ("apex industrial supply", "Apex Industrial Supply"),
        ]
        for key, label in known:
            if key in low:
                return label
        m = re.search(r"(?:to|for|vendor|from)\s+([A-Z][A-Za-z0-9&-]+(?:\s+[A-Z][A-Za-z0-9&-]+){0,3})", text)
        if m:
            cand = m.group(1).strip()
            if cand.lower() not in {"invoice", "wire", "payment", "approval", "check"}:
                return cand
        return "Atacama Lithium Logistics"

    @staticmethod
    def _extract_site(text: str) -> str:
        m = re.search(
            r"(?:at|in|for|shipment|site|port|corridor)\s+([A-Za-z0-9#-]+(?:\s+[A-Za-z0-9#-]+){0,3})",
            text,
            flags=re.IGNORECASE,
        )
        if m:
            return m.group(1).strip(" .,!?")
        return "Atacama Sector 4"

    @staticmethod
    def _extract_email(text: str) -> str:
        m = re.search(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", text)
        return m.group(0) if m else ""

    async def _call_openai_compatible(self, call_sid: str, messages: list[dict[str, str]]) -> AgentTurnResult:
        url = f"{self.settings.openai_base_url.rstrip('/')}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.settings.openai_api_key}",
            "Content-Type": "application/json",
        }
        chat_messages: list[dict[str, Any]] = [{"role": "system", "content": SYSTEM_PROMPT}, *messages]
        tool_results: list[dict[str, Any]] = []
        should_end = False
        handoff_data: dict[str, Any] | None = None

        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                url,
                headers=headers,
                json={
                    "model": self.settings.llm_model,
                    "messages": chat_messages,
                    "tools": TOOL_DEFINITIONS,
                    "tool_choice": "auto",
                    "temperature": 0.2,
                },
            )
            resp.raise_for_status()
            data = resp.json()
            msg = data["choices"][0]["message"]
            tool_calls = msg.get("tool_calls") or []
            if tool_calls:
                chat_messages.append(msg)
                for tc in tool_calls:
                    fn_name = tc["function"]["name"]
                    fn_args = json.loads(tc["function"].get("arguments") or "{}")
                    result = self.tools.execute(call_sid, fn_name, fn_args)
                    tool_results.append(result)
                    if result.get("should_end_session"):
                        should_end = True
                        handoff_data = result.get("handoff")
                    chat_messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc["id"],
                            "content": json.dumps(result),
                        }
                    )
                resp2 = await client.post(
                    url,
                    headers=headers,
                    json={
                        "model": self.settings.llm_model,
                        "messages": chat_messages,
                        "temperature": 0.2,
                    },
                )
                resp2.raise_for_status()
                text = resp2.json()["choices"][0]["message"].get("content") or "Done."
            else:
                text = msg.get("content") or "How can I assist you?"
        return AgentTurnResult(
            text=text.strip(),
            tool_results=tool_results,
            should_end_session=should_end,
            handoff_data=handoff_data,
        )

    async def _call_anthropic(self, call_sid: str, messages: list[dict[str, str]]) -> AgentTurnResult:
        headers = {
            "x-api-key": self.settings.anthropic_api_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        }
        anthropic_tools = [
            {
                "name": t["function"]["name"],
                "description": t["function"]["description"],
                "input_schema": t["function"]["parameters"],
            }
            for t in TOOL_DEFINITIONS
        ]
        conv: list[dict[str, Any]] = [{"role": m["role"], "content": m["content"]} for m in messages]
        tool_results: list[dict[str, Any]] = []
        should_end = False
        handoff_data: dict[str, Any] | None = None

        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                "https://api.anthropic.com/v1/messages",
                headers=headers,
                json={
                    "model": self.settings.anthropic_model,
                    "max_tokens": 350,
                    "system": SYSTEM_PROMPT,
                    "tools": anthropic_tools,
                    "messages": conv,
                },
            )
            resp.raise_for_status()
            body = resp.json()
            blocks = body.get("content", [])
            tool_uses = [b for b in blocks if b.get("type") == "tool_use"]
            if tool_uses:
                conv.append({"role": "assistant", "content": blocks})
                tool_result_blocks = []
                for tu in tool_uses:
                    res = self.tools.execute(call_sid, tu["name"], tu.get("input") or {})
                    tool_results.append(res)
                    if res.get("should_end_session"):
                        should_end = True
                        handoff_data = res.get("handoff")
                    tool_result_blocks.append(
                        {
                            "type": "tool_result",
                            "tool_use_id": tu["id"],
                            "content": json.dumps(res),
                        }
                    )
                conv.append({"role": "user", "content": tool_result_blocks})
                resp2 = await client.post(
                    "https://api.anthropic.com/v1/messages",
                    headers=headers,
                    json={
                        "model": self.settings.anthropic_model,
                        "max_tokens": 300,
                        "system": SYSTEM_PROMPT,
                        "messages": conv,
                    },
                )
                resp2.raise_for_status()
                text_parts = [
                    b.get("text", "") for b in resp2.json().get("content", []) if b.get("type") == "text"
                ]
                text = " ".join(p.strip() for p in text_parts if p.strip()) or "Action completed."
            else:
                text_parts = [b.get("text", "") for b in blocks if b.get("type") == "text"]
                text = " ".join(p.strip() for p in text_parts if p.strip()) or "How can I assist?"
        return AgentTurnResult(
            text=text,
            tool_results=tool_results,
            should_end_session=should_end,
            handoff_data=handoff_data,
        )

    async def _call_gemini(self, call_sid: str, messages: list[dict[str, str]]) -> AgentTurnResult:
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self.settings.gemini_model}:generateContent?key={self.settings.gemini_api_key}"
        )
        prompt_text = SYSTEM_PROMPT + "\n\n" + "\n".join(
            f"{m['role'].upper()}: {m['content']}" for m in messages
        )
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                url,
                json={"contents": [{"parts": [{"text": prompt_text}]}]},
            )
            resp.raise_for_status()
            data = resp.json()
            text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
        return AgentTurnResult(text=text)
