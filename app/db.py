from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class EventBus:
    """In-memory pub/sub fan-out for Server-Sent Events on the live ops dashboard."""

    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=200)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(q)

    def publish(self, event_type: str, data: dict[str, Any]) -> None:
        payload = {"event": event_type, "timestamp": utc_now_iso(), "data": data}
        for q in list(self._subscribers):
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                try:
                    q.get_nowait()
                    q.put_nowait(payload)
                except asyncio.QueueEmpty:
                    pass


class Database:
    """SQLite persistence layer for calls, transcripts, tickets, reviews, and audit ledger."""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self.connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS calls (
                    call_sid TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    caller_from TEXT NOT NULL DEFAULT '',
                    caller_to TEXT NOT NULL DEFAULT '',
                    direction TEXT NOT NULL DEFAULT 'inbound',
                    status TEXT NOT NULL DEFAULT 'in-progress',
                    intent TEXT NOT NULL DEFAULT 'general',
                    barge_in_count INTEGER NOT NULL DEFAULT 0,
                    handoff_json TEXT,
                    started_at TEXT NOT NULL,
                    ended_at TEXT
                );

                CREATE TABLE IF NOT EXISTS call_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    call_sid TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    speaker TEXT NOT NULL DEFAULT 'system',
                    content TEXT NOT NULL DEFAULT '',
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_call_events_call_sid ON call_events(call_sid, id);

                CREATE TABLE IF NOT EXISTS dispatch_tickets (
                    ticket_id TEXT PRIMARY KEY,
                    call_sid TEXT NOT NULL,
                    category TEXT NOT NULL,
                    site_or_shipment TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    sla_hours INTEGER NOT NULL,
                    summary TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'OPEN',
                    policy_verdict TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS ops_reviews (
                    review_id TEXT PRIMARY KEY,
                    call_sid TEXT NOT NULL,
                    topic TEXT NOT NULL,
                    requested_time TEXT NOT NULL,
                    participant_email TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'SCHEDULED',
                    policy_verdict TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    seq INTEGER NOT NULL UNIQUE,
                    timestamp TEXT NOT NULL,
                    call_sid TEXT NOT NULL,
                    action TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    policy_verdict TEXT NOT NULL,
                    rule_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    prev_hash TEXT NOT NULL,
                    entry_hash TEXT NOT NULL
                );
                """
            )

    def upsert_call(
        self,
        call_sid: str,
        session_id: str,
        caller_from: str = "",
        caller_to: str = "",
        direction: str = "inbound",
        status: str = "in-progress",
    ) -> dict[str, Any]:
        now = utc_now_iso()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO calls (call_sid, session_id, caller_from, caller_to, direction, status, started_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(call_sid) DO UPDATE SET
                    session_id = excluded.session_id,
                    status = excluded.status
                """,
                (call_sid, session_id, caller_from, caller_to, direction, status, now),
            )
            row = conn.execute("SELECT * FROM calls WHERE call_sid = ?", (call_sid,)).fetchone()
            return dict(row)

    def update_call(
        self,
        call_sid: str,
        *,
        status: str | None = None,
        intent: str | None = None,
        increment_barge_in: bool = False,
        handoff: dict[str, Any] | None = None,
        ended: bool = False,
    ) -> dict[str, Any] | None:
        sets: list[str] = []
        params: list[Any] = []
        if status is not None:
            sets.append("status = ?")
            params.append(status)
        if intent is not None:
            sets.append("intent = ?")
            params.append(intent)
        if increment_barge_in:
            sets.append("barge_in_count = barge_in_count + 1")
        if handoff is not None:
            sets.append("handoff_json = ?")
            params.append(json.dumps(handoff, sort_keys=True))
        if ended:
            sets.append("ended_at = ?")
            params.append(utc_now_iso())
        if not sets:
            return None
        params.append(call_sid)
        with self.connect() as conn:
            conn.execute(f"UPDATE calls SET {', '.join(sets)} WHERE call_sid = ?", params)
            row = conn.execute("SELECT * FROM calls WHERE call_sid = ?", (call_sid,)).fetchone()
            return dict(row) if row else None

    def add_call_event(
        self,
        call_sid: str,
        event_type: str,
        speaker: str,
        content: str,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        meta_str = json.dumps(metadata or {}, sort_keys=True)
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO call_events (call_sid, event_type, speaker, content, metadata_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (call_sid, event_type, speaker, content, meta_str, now),
            )
            row = conn.execute("SELECT * FROM call_events WHERE id = ?", (cur.lastrowid,)).fetchone()
            return dict(row)

    def list_calls(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.connect() as conn:
            calls = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM calls ORDER BY started_at DESC LIMIT ?", (limit,)
                ).fetchall()
            ]
            for c in calls:
                events = conn.execute(
                    "SELECT * FROM call_events WHERE call_sid = ? ORDER BY id ASC",
                    (c["call_sid"],),
                ).fetchall()
                c["events"] = [
                    {
                        **dict(e),
                        "metadata": json.loads(e["metadata_json"] or "{}"),
                    }
                    for e in events
                ]
                c["handoff"] = json.loads(c["handoff_json"]) if c.get("handoff_json") else None
            return calls

    def create_ticket(
        self,
        ticket_id: str,
        call_sid: str,
        category: str,
        site_or_shipment: str,
        severity: str,
        sla_hours: int,
        summary: str,
        policy_verdict: str,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO dispatch_tickets
                (ticket_id, call_sid, category, site_or_shipment, severity, sla_hours, summary, status, policy_verdict, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?)
                """,
                (ticket_id, call_sid, category, site_or_shipment, severity, sla_hours, summary, policy_verdict, now),
            )
            row = conn.execute(
                "SELECT * FROM dispatch_tickets WHERE ticket_id = ?", (ticket_id,)
            ).fetchone()
            return dict(row)

    def list_tickets(self, limit: int = 100) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM dispatch_tickets ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    def create_ops_review(
        self,
        review_id: str,
        call_sid: str,
        topic: str,
        requested_time: str,
        participant_email: str,
        policy_verdict: str,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO ops_reviews
                (review_id, call_sid, topic, requested_time, participant_email, status, policy_verdict, created_at)
                VALUES (?, ?, ?, ?, ?, 'SCHEDULED', ?, ?)
                """,
                (review_id, call_sid, topic, requested_time, participant_email, policy_verdict, now),
            )
            row = conn.execute(
                "SELECT * FROM ops_reviews WHERE review_id = ?", (review_id,)
            ).fetchone()
            return dict(row)

    def list_ops_reviews(self, limit: int = 100) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM ops_reviews ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    def next_sequence(self, table: str) -> int:
        with self.connect() as conn:
            row = conn.execute(f"SELECT COUNT(*) AS cnt FROM {table}").fetchone()
            return int(row["cnt"]) + 1
