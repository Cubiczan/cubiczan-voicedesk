from __future__ import annotations

from pathlib import Path

from app.db import Database
from app.governance import GovernanceEngine


def test_invoice_governance_rules(tmp_path: Path):
    db = Database(str(tmp_path / "gov.db"))
    gov = GovernanceEngine(db, dual_approval_threshold_usd=25000.0)

    # 1. Auto-approved under $25K for allowlisted vendor
    d1 = gov.evaluate_invoice_approval(
        vendor="Atacama Lithium Logistics",
        amount_usd=18500.0,
        invoice_id="INV-1001",
    )
    assert d1.verdict == "APPROVED"
    assert d1.rule_id == "FIN-STD-005"

    # 2. Dual sign-off required above $25K with 1 approver
    d2 = gov.evaluate_invoice_approval(
        vendor="Nordic Cobalt Refining",
        amount_usd=42000.0,
        invoice_id="INV-2002",
        approver_count=1,
    )
    assert d2.verdict == "REQUIRES_DUAL_SIGNOFF"
    assert d2.rule_id == "FIN-DUAL-004"

    # 3. Approved above $25K when 2 approvers verified
    d3 = gov.evaluate_invoice_approval(
        vendor="Nordic Cobalt Refining",
        amount_usd=42000.0,
        invoice_id="INV-2002",
        approver_count=2,
    )
    assert d3.verdict == "APPROVED"
    assert d3.rule_id == "FIN-DUAL-004-SATISFIED"

    # 4. Blocked sanctioned vendor (regardless of amount)
    d4 = gov.evaluate_invoice_approval(
        vendor="Ural Opaque Metals",
        amount_usd=500.0,
        invoice_id="INV-9999",
    )
    assert d4.verdict == "BLOCKED_POLICY"
    assert d4.rule_id == "FIN-SANCTIONS-001"

    # 5. Blocked unapproved vendor above $5,000
    d5 = gov.evaluate_invoice_approval(
        vendor="Unverified Shell LLC",
        amount_usd=12000.0,
        invoice_id="INV-3003",
    )
    assert d5.verdict == "BLOCKED_POLICY"
    assert d5.rule_id == "FIN-ALLOWLIST-003"


def test_hash_chain_verification_and_tamper_detection(tmp_path: Path):
    db = Database(str(tmp_path / "chain.db"))
    gov = GovernanceEngine(db)

    e1 = gov.record_audit(
        call_sid="CA_CHAIN_1",
        action="check_invoice_approval",
        actor="voicedesk-agent",
        policy_verdict="APPROVED",
        rule_id="FIN-STD-005",
        payload={"invoice_id": "INV-1", "amount_usd": 9000},
    )
    e2 = gov.record_audit(
        call_sid="CA_CHAIN_1",
        action="create_dispatch_ticket",
        actor="voicedesk-agent",
        policy_verdict="APPROVED",
        rule_id="OPS-DISPATCH-P1",
        payload={"ticket_id": "DISP-1001"},
    )
    assert e2["prev_hash"] == e1["entry_hash"]

    ok = gov.verify_chain()
    assert ok["valid"] is True
    assert ok["checked_entries"] == 2
    assert ok["head_hash"] == e2["entry_hash"]

    # Tamper directly with SQLite row 1 payload -> verify_chain MUST detect it
    with db.connect() as conn:
        conn.execute(
            "UPDATE audit_log SET payload_json = ? WHERE seq = 1",
            ('{"invoice_id":"INV-1","amount_usd":999999}',),
        )

    tampered = gov.verify_chain()
    assert tampered["valid"] is False
    assert tampered["broken_at_seq"] == 1
    assert "tampered" in tampered["reason"].lower()
