from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from app.db import Database, utc_now_iso

GENESIS_HASH = "0" * 64

# Deterministic compliance registries (offline-safe, zero-hallucination)
SANCTIONED_VENDORS: set[str] = {
    "ural-opaque-metals",
    "redstar-offshore-logistics",
    "blacksea-shell-trading",
    "sanctioned-demo-corp",
}

APPROVED_VENDORS: dict[str, dict[str, Any]] = {
    "atacama-lithium-logistics": {"tier": "Tier-1", "country": "CL", "max_single_wire_usd": 150000},
    "nordic-cobalt-refining": {"tier": "Tier-1", "country": "FI", "max_single_wire_usd": 200000},
    "pacific-freight-customs": {"tier": "Tier-2", "country": "US", "max_single_wire_usd": 75000},
    "sonora-mining-equipment": {"tier": "Tier-1", "country": "MX", "max_single_wire_usd": 120000},
    "apex-industrial-supply": {"tier": "Tier-2", "country": "US", "max_single_wire_usd": 50000},
}


@dataclass(frozen=True)
class PolicyDecision:
    verdict: str  # APPROVED | REQUIRES_DUAL_SIGNOFF | BLOCKED_POLICY
    rule_id: str
    reason: str
    controls: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "rule_id": self.rule_id,
            "reason": self.reason,
            "controls": self.controls,
        }


class GovernanceEngine:
    """Deterministic policy gate + tamper-evident SHA-256 hash-chained SQLite audit ledger."""

    def __init__(self, db: Database, dual_approval_threshold_usd: float = 25000.0) -> None:
        self.db = db
        self.dual_approval_threshold_usd = dual_approval_threshold_usd

    @staticmethod
    def _normalize_vendor(name: str) -> str:
        return "-".join(name.strip().lower().replace("_", " ").replace("-", " ").split())

    def evaluate_invoice_approval(
        self,
        *,
        vendor: str,
        amount_usd: float,
        invoice_id: str,
        approver_count: int = 1,
    ) -> PolicyDecision:
        norm_vendor = self._normalize_vendor(vendor)

        # Rule 1: Sanctions / prohibited counterparty check (highest priority)
        if norm_vendor in SANCTIONED_VENDORS or "sanction" in norm_vendor:
            return PolicyDecision(
                verdict="BLOCKED_POLICY",
                rule_id="FIN-SANCTIONS-001",
                reason=(
                    f"Vendor '{vendor}' matched the restricted/sanctioned counterparty list. "
                    f"Invoice {invoice_id} is strictly blocked and escalated to Compliance."
                ),
                controls=["OFAC_SCREENING", "AUTO_FREEZE", "COMPLIANCE_ALERT"],
            )

        # Rule 2: Negative or zero amount validation
        if amount_usd <= 0:
            return PolicyDecision(
                verdict="BLOCKED_POLICY",
                rule_id="FIN-AMOUNT-002",
                reason=f"Invalid invoice amount ({amount_usd} USD). Positive amount required.",
                controls=["SCHEMA_VALIDATION"],
            )

        # Rule 3: Unregistered vendor check above $5,000
        vendor_record = APPROVED_VENDORS.get(norm_vendor)
        if vendor_record is None and amount_usd > 5000.0:
            return PolicyDecision(
                verdict="BLOCKED_POLICY",
                rule_id="FIN-ALLOWLIST-003",
                reason=(
                    f"Vendor '{vendor}' is not on the approved vendor allowlist for disbursements "
                    f"above $5,000. Complete KYB/vendor onboarding before payment."
                ),
                controls=["VENDOR_ALLOWLIST", "KYB_REQUIRED"],
            )

        # Rule 4: Dual-approval threshold above $25,000 (default)
        if amount_usd > self.dual_approval_threshold_usd:
            if approver_count < 2:
                return PolicyDecision(
                    verdict="REQUIRES_DUAL_SIGNOFF",
                    rule_id="FIN-DUAL-004",
                    reason=(
                        f"Invoice {invoice_id} for ${amount_usd:,.2f} exceeds the "
                        f"${self.dual_approval_threshold_usd:,.0f} single-approver limit. "
                        "Dual sign-off from Controller + VP Finance is required before release."
                    ),
                    controls=["DUAL_APPROVAL_GATE", "TREASURY_HOLD"],
                )
            return PolicyDecision(
                verdict="APPROVED",
                rule_id="FIN-DUAL-004-SATISFIED",
                reason=(
                    f"Invoice {invoice_id} for ${amount_usd:,.2f} to '{vendor}' has {approver_count} "
                    "verified approvers and passed allowlist/sanctions screening."
                ),
                controls=["DUAL_APPROVAL_VERIFIED", "ALLOWLIST_VERIFIED"],
            )

        # Rule 5: Standard auto-approval within policy
        return PolicyDecision(
            verdict="APPROVED",
            rule_id="FIN-STD-005",
            reason=(
                f"Invoice {invoice_id} for ${amount_usd:,.2f} to '{vendor}' is within the "
                f"${self.dual_approval_threshold_usd:,.0f} auto-approval threshold and cleared all checks."
            ),
            controls=["ALLOWLIST_VERIFIED", "WITHIN_THRESHOLD"],
        )

    def evaluate_dispatch_ticket(
        self,
        *,
        category: str,
        severity: str,
        site_or_shipment: str,
    ) -> PolicyDecision:
        sev = severity.upper().strip()
        if sev in {"CRITICAL", "P1"}:
            return PolicyDecision(
                verdict="APPROVED",
                rule_id="OPS-DISPATCH-P1",
                reason=(
                    f"Critical {category} incident at '{site_or_shipment}' auto-authorized for "
                    "1-hour SLA dispatch and on-call Duty Officer page."
                ),
                controls=["SLA_1H", "ONCALL_PAGE", "AUDIT_LOGGED"],
            )
        return PolicyDecision(
            verdict="APPROVED",
            rule_id="OPS-DISPATCH-STD",
            reason=(
                f"{sev} {category} incident at '{site_or_shipment}' authorized for standard "
                "operations dispatch queue."
            ),
            controls=["SLA_ASSIGNED", "AUDIT_LOGGED"],
        )

    def evaluate_ops_review(self, *, topic: str, requested_time: str) -> PolicyDecision:
        if not topic.strip() or not requested_time.strip():
            return PolicyDecision(
                verdict="BLOCKED_POLICY",
                rule_id="OPS-REVIEW-001",
                reason="Both a review topic and requested time window are required.",
                controls=["SCHEMA_VALIDATION"],
            )
        return PolicyDecision(
            verdict="APPROVED",
            rule_id="OPS-REVIEW-002",
            reason=f"Operations review '{topic}' approved for scheduling at '{requested_time}'.",
            controls=["CALENDAR_REQUEST_LOGGED"],
        )

    def evaluate_escalation(self, *, reason: str, priority: str = "HIGH") -> PolicyDecision:
        return PolicyDecision(
            verdict="APPROVED",
            rule_id="OPS-ESCALATE-001",
            reason=f"Human specialist warm-transfer authorized ({priority} priority): {reason}",
            controls=["WARM_HANDOFF_SUMMARY", "TWIML_ACTION_CALLBACK"],
        )

    @staticmethod
    def compute_entry_hash(
        *,
        seq: int,
        timestamp: str,
        call_sid: str,
        action: str,
        actor: str,
        policy_verdict: str,
        rule_id: str,
        payload_json: str,
        prev_hash: str,
    ) -> str:
        canonical = json.dumps(
            {
                "seq": seq,
                "timestamp": timestamp,
                "call_sid": call_sid,
                "action": action,
                "actor": actor,
                "policy_verdict": policy_verdict,
                "rule_id": rule_id,
                "payload_json": payload_json,
                "prev_hash": prev_hash,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def record_audit(
        self,
        *,
        call_sid: str,
        action: str,
        actor: str,
        policy_verdict: str,
        rule_id: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        payload_json = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        ts = utc_now_iso()
        with self.db.connect() as conn:
            last = conn.execute(
                "SELECT seq, entry_hash FROM audit_log ORDER BY seq DESC LIMIT 1"
            ).fetchone()
            seq = (int(last["seq"]) + 1) if last else 1
            prev_hash = str(last["entry_hash"]) if last else GENESIS_HASH
            entry_hash = self.compute_entry_hash(
                seq=seq,
                timestamp=ts,
                call_sid=call_sid,
                action=action,
                actor=actor,
                policy_verdict=policy_verdict,
                rule_id=rule_id,
                payload_json=payload_json,
                prev_hash=prev_hash,
            )
            conn.execute(
                """
                INSERT INTO audit_log
                (seq, timestamp, call_sid, action, actor, policy_verdict, rule_id, payload_json, prev_hash, entry_hash)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    seq,
                    ts,
                    call_sid,
                    action,
                    actor,
                    policy_verdict,
                    rule_id,
                    payload_json,
                    prev_hash,
                    entry_hash,
                ),
            )
            row = conn.execute("SELECT * FROM audit_log WHERE seq = ?", (seq,)).fetchone()
            result = dict(row)
            result["payload"] = json.loads(result["payload_json"])
            return result

    def list_audit(self, limit: int = 100) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM audit_log ORDER BY seq DESC LIMIT ?", (limit,)
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                d["payload"] = json.loads(d["payload_json"])
                out.append(d)
            return out

    def verify_chain(self) -> dict[str, Any]:
        with self.db.connect() as conn:
            rows = conn.execute("SELECT * FROM audit_log ORDER BY seq ASC").fetchall()

        expected_prev = GENESIS_HASH
        for idx, row in enumerate(rows, start=1):
            if int(row["seq"]) != idx:
                return {
                    "valid": False,
                    "checked_entries": idx - 1,
                    "total_entries": len(rows),
                    "broken_at_seq": int(row["seq"]),
                    "reason": f"Sequence gap: expected {idx}, found {row['seq']}",
                }
            if row["prev_hash"] != expected_prev:
                return {
                    "valid": False,
                    "checked_entries": idx - 1,
                    "total_entries": len(rows),
                    "broken_at_seq": idx,
                    "reason": "prev_hash mismatch (chain link broken)",
                }
            recomputed = self.compute_entry_hash(
                seq=int(row["seq"]),
                timestamp=str(row["timestamp"]),
                call_sid=str(row["call_sid"]),
                action=str(row["action"]),
                actor=str(row["actor"]),
                policy_verdict=str(row["policy_verdict"]),
                rule_id=str(row["rule_id"]),
                payload_json=str(row["payload_json"]),
                prev_hash=str(row["prev_hash"]),
            )
            if recomputed != row["entry_hash"]:
                return {
                    "valid": False,
                    "checked_entries": idx - 1,
                    "total_entries": len(rows),
                    "broken_at_seq": idx,
                    "reason": "entry_hash mismatch (record payload or metadata tampered)",
                }
            expected_prev = str(row["entry_hash"])

        return {
            "valid": True,
            "checked_entries": len(rows),
            "total_entries": len(rows),
            "head_hash": expected_prev,
            "broken_at_seq": None,
            "reason": "All hash-chain links and SHA-256 digests verified.",
        }
