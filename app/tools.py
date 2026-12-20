from __future__ import annotations

from typing import Any

from app.db import Database, EventBus
from app.governance import GovernanceEngine

SEVERITY_SLA_HOURS: dict[str, int] = {
    "CRITICAL": 1,
    "P1": 1,
    "HIGH": 4,
    "P2": 4,
    "MEDIUM": 12,
    "P3": 12,
    "LOW": 24,
    "P4": 24,
}

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "create_dispatch_ticket",
            "description": (
                "Create a governed field or supply-chain incident dispatch ticket "
                "(e.g., delayed shipment, mine-site equipment fault, customs hold) "
                "with automatic SLA assignment."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "category": {
                        "type": "string",
                        "enum": ["supply_chain", "mine_equipment", "customs_hold", "safety", "general_ops"],
                    },
                    "site_or_shipment": {"type": "string", "description": "Site name, corridor, or shipment ID"},
                    "severity": {
                        "type": "string",
                        "enum": ["CRITICAL", "HIGH", "MEDIUM", "LOW"],
                    },
                    "summary": {"type": "string", "description": "Concise operational summary of the incident"},
                },
                "required": ["category", "site_or_shipment", "severity", "summary"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_invoice_approval",
            "description": (
                "Run deterministic governance & compliance checks on an AP invoice or wire disbursement "
                "(sanctions screening, vendor allowlist, and $25,000 dual-approval threshold)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "invoice_id": {"type": "string", "description": "Invoice or wire reference ID"},
                    "vendor": {"type": "string", "description": "Vendor or counterparty legal name"},
                    "amount_usd": {"type": "number", "description": "Invoice amount in US dollars"},
                    "approver_count": {
                        "type": "integer",
                        "description": "Number of verified approvers already signed off (default 1)",
                        "default": 1,
                    },
                },
                "required": ["invoice_id", "vendor", "amount_usd"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "schedule_ops_review",
            "description": "Book or reschedule an operations, treasury, or supply-chain review meeting.",
            "parameters": {
                "type": "object",
                "properties": {
                    "topic": {"type": "string", "description": "Review agenda or incident reference"},
                    "requested_time": {"type": "string", "description": "Requested date/time window"},
                    "participant_email": {"type": "string", "description": "Optional caller or stakeholder email"},
                },
                "required": ["topic", "requested_time"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "escalate_to_human",
            "description": (
                "Prepare a warm transfer / escalation to a human operations or finance specialist "
                "and end the ConversationRelay session with structured handoffData."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "reason": {"type": "string", "description": "Why human intervention is needed"},
                    "priority": {"type": "string", "enum": ["CRITICAL", "HIGH", "NORMAL"], "default": "HIGH"},
                    "summary": {"type": "string", "description": "Briefing summary for the receiving specialist"},
                },
                "required": ["reason", "summary"],
            },
        },
    },
]


class ToolExecutor:
    """Executes governed VoiceDesk tools and records hash-chained audit entries."""

    def __init__(self, db: Database, governance: GovernanceEngine, bus: EventBus) -> None:
        self.db = db
        self.governance = governance
        self.bus = bus

    def execute(self, call_sid: str, name: str, args: dict[str, Any], actor: str = "voicedesk-agent") -> dict[str, Any]:
        if name == "create_dispatch_ticket":
            return self._create_dispatch_ticket(call_sid, args, actor)
        if name == "check_invoice_approval":
            return self._check_invoice_approval(call_sid, args, actor)
        if name == "schedule_ops_review":
            return self._schedule_ops_review(call_sid, args, actor)
        if name == "escalate_to_human":
            return self._escalate_to_human(call_sid, args, actor)
        raise ValueError(f"Unknown tool: {name}")

    def _create_dispatch_ticket(self, call_sid: str, args: dict[str, Any], actor: str) -> dict[str, Any]:
        category = str(args.get("category", "general_ops"))
        site_or_shipment = str(args.get("site_or_shipment", "Unspecified Site"))
        severity = str(args.get("severity", "HIGH")).upper()
        summary = str(args.get("summary", "Field incident reported via voice hotline"))
        sla_hours = SEVERITY_SLA_HOURS.get(severity, 12)

        decision = self.governance.evaluate_dispatch_ticket(
            category=category,
            severity=severity,
            site_or_shipment=site_or_shipment,
        )
        seq = self.db.next_sequence("dispatch_tickets")
        ticket_id = f"DISP-{1000 + seq}"
        ticket = self.db.create_ticket(
            ticket_id=ticket_id,
            call_sid=call_sid,
            category=category,
            site_or_shipment=site_or_shipment,
            severity=severity,
            sla_hours=sla_hours,
            summary=summary,
            policy_verdict=decision.verdict,
        )
        audit = self.governance.record_audit(
            call_sid=call_sid,
            action="create_dispatch_ticket",
            actor=actor,
            policy_verdict=decision.verdict,
            rule_id=decision.rule_id,
            payload={"ticket": ticket, "decision": decision.to_dict()},
        )
        self.db.update_call(call_sid, intent="field_dispatch")
        self.bus.publish("ticket_created", {"ticket": ticket, "audit_seq": audit["seq"]})
        self.bus.publish("audit_recorded", audit)
        return {
            "tool": "create_dispatch_ticket",
            "ticket": ticket,
            "policy": decision.to_dict(),
            "audit_seq": audit["seq"],
            "audit_hash": audit["entry_hash"][:16],
        }

    def _check_invoice_approval(self, call_sid: str, args: dict[str, Any], actor: str) -> dict[str, Any]:
        invoice_id = str(args.get("invoice_id", "INV-UNKNOWN"))
        vendor = str(args.get("vendor", "Unknown Vendor"))
        amount_usd = float(args.get("amount_usd", 0.0))
        approver_count = int(args.get("approver_count", 1))

        decision = self.governance.evaluate_invoice_approval(
            vendor=vendor,
            amount_usd=amount_usd,
            invoice_id=invoice_id,
            approver_count=approver_count,
        )
        audit = self.governance.record_audit(
            call_sid=call_sid,
            action="check_invoice_approval",
            actor=actor,
            policy_verdict=decision.verdict,
            rule_id=decision.rule_id,
            payload={
                "invoice_id": invoice_id,
                "vendor": vendor,
                "amount_usd": amount_usd,
                "approver_count": approver_count,
                "decision": decision.to_dict(),
            },
        )
        self.db.update_call(call_sid, intent="invoice_governance")
        self.bus.publish("audit_recorded", audit)
        return {
            "tool": "check_invoice_approval",
            "invoice_id": invoice_id,
            "vendor": vendor,
            "amount_usd": amount_usd,
            "policy": decision.to_dict(),
            "audit_seq": audit["seq"],
            "audit_hash": audit["entry_hash"][:16],
        }

    def _schedule_ops_review(self, call_sid: str, args: dict[str, Any], actor: str) -> dict[str, Any]:
        topic = str(args.get("topic", "Operations Review"))
        requested_time = str(args.get("requested_time", "Next business day 10:00 AM"))
        participant_email = str(args.get("participant_email", ""))

        decision = self.governance.evaluate_ops_review(topic=topic, requested_time=requested_time)
        review: dict[str, Any] | None = None
        if decision.verdict == "APPROVED":
            seq = self.db.next_sequence("ops_reviews")
            review_id = f"REV-{2000 + seq}"
            review = self.db.create_ops_review(
                review_id=review_id,
                call_sid=call_sid,
                topic=topic,
                requested_time=requested_time,
                participant_email=participant_email,
                policy_verdict=decision.verdict,
            )
        audit = self.governance.record_audit(
            call_sid=call_sid,
            action="schedule_ops_review",
            actor=actor,
            policy_verdict=decision.verdict,
            rule_id=decision.rule_id,
            payload={"review": review, "decision": decision.to_dict()},
        )
        self.db.update_call(call_sid, intent="ops_review")
        self.bus.publish("audit_recorded", audit)
        return {
            "tool": "schedule_ops_review",
            "review": review,
            "policy": decision.to_dict(),
            "audit_seq": audit["seq"],
            "audit_hash": audit["entry_hash"][:16],
        }

    def _escalate_to_human(self, call_sid: str, args: dict[str, Any], actor: str) -> dict[str, Any]:
        reason = str(args.get("reason", "Caller requested a human specialist"))
        priority = str(args.get("priority", "HIGH")).upper()
        summary = str(args.get("summary", reason))

        decision = self.governance.evaluate_escalation(reason=reason, priority=priority)
        handoff = {
            "action": "warm_transfer",
            "reason": reason,
            "priority": priority,
            "summary": summary,
            "policy_verdict": decision.verdict,
            "rule_id": decision.rule_id,
        }
        audit = self.governance.record_audit(
            call_sid=call_sid,
            action="escalate_to_human",
            actor=actor,
            policy_verdict=decision.verdict,
            rule_id=decision.rule_id,
            payload={"handoff": handoff, "decision": decision.to_dict()},
        )
        self.db.update_call(call_sid, intent="human_escalation", handoff=handoff)
        self.bus.publish("escalation_triggered", {"call_sid": call_sid, "handoff": handoff})
        self.bus.publish("audit_recorded", audit)
        return {
            "tool": "escalate_to_human",
            "handoff": handoff,
            "should_end_session": True,
            "policy": decision.to_dict(),
            "audit_seq": audit["seq"],
            "audit_hash": audit["entry_hash"][:16],
        }
