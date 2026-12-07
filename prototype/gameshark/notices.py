"""System notices: one OS notification per committed event, owed to the holding surface.

A notice row is inserted in the same transaction as the event it describes (a companion
feed row, or an assistant reply). That is the checkpoint, and it happens before any
surface is told and before any notification is posted. The row stays pending until the
surface that holds presence acknowledges it. The ack runs in one transaction with the
lease guard and the presence guard, so a stale generation or another surface cannot
authorize a post and cannot mark the row done.

The ack is the authorization, written before the OS call. Notification Center cannot be
probed and will not collapse a banner that was already shown, so the surface posts only
after a fresh ack. A crash after that ack commits and before the system call can drop
that one banner; offering it again could show a second one, so a done notice is never
offered again. A denied permission, Focus, a silent switch, or a phone iOS has suspended
are the same gap: one authorization, and the OS may not present it.

Nothing here touches GitHub or any other network. Ids are derived from the event, so a
replayed insert is the same row.
"""

from __future__ import annotations

import sqlite3

from gameshark.clock import Clock
from gameshark.lease import LeaseManager
from gameshark.presence import PresenceManager
from gameshark.store import write_txn

PENDING = "pending"
DONE = "done"
FEED = "feed"
REPLY = "reply"
PAGE = 20
_TITLE = 80
_BODY = 180


def feed_id(op_key: str) -> str:
    return f"feed:{op_key}"


def reply_id(conversation_id: str, seq: int) -> str:
    return f"reply:{conversation_id}:{seq}"


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def insert_feed(conn: sqlite3.Connection, agent_id: str, op_key: str, repo: str, pr: int,
                summary: str, created: float) -> None:
    """Record the notice for a feed row just inserted in this same transaction."""
    conn.execute(
        "INSERT OR IGNORE INTO system_notices(id, agent_id, kind, title, body, created, "
        "status) VALUES(?,?,?,?,?,?,?)",
        (feed_id(op_key), agent_id, FEED, _clip(f"Stark · {repo}#{pr}", _TITLE),
         _clip(summary, _BODY), created, PENDING),
    )


def insert_reply(conn: sqlite3.Connection, agent_id: str, conversation_id: str, seq: int,
                 text: str, created: float) -> None:
    """Record the notice for an assistant reply just inserted in this same transaction."""
    if not text.strip():
        return
    conn.execute(
        "INSERT OR IGNORE INTO system_notices(id, agent_id, kind, title, body, created, "
        "status) VALUES(?,?,?,?,?,?,?)",
        (reply_id(conversation_id, seq), agent_id, REPLY, "Stark", _clip(text, _BODY),
         created, PENDING),
    )


def make_reply_recorder(agent_id: str, conversation_id: str):
    """Journal hook: only the companion conversation's replies become notices."""

    def record(conn: sqlite3.Connection, cid: str, seq: int, text: str, created: float) -> None:
        if cid == conversation_id:
            insert_reply(conn, agent_id, cid, seq, text, created)

    return record


def pending(conn: sqlite3.Connection, agent_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT id, kind, title, body FROM system_notices WHERE agent_id=? AND status=? "
        "ORDER BY created, id LIMIT ?",
        (agent_id, PENDING, PAGE),
    ).fetchall()
    return [{"id": r["id"], "kind": r["kind"], "title": r["title"], "body": r["body"]}
            for r in rows]


def acknowledge(conn: sqlite3.Connection, agent_id: str, lease: LeaseManager, generation: int,
                presence: PresenceManager, surface: str, presence_gen: int, notice_id: str,
                clock: Clock) -> bool:
    """Authorize one post. True when this ack moved the row to done; False when it was already.

    Raises StalePresence when surface does not hold presence at presence_gen, and LookupError
    when the id is not a notice. Both leave the row unchanged.
    """
    with write_txn(conn):
        lease.guard_in_txn(generation)
        presence.guard_surface_in_txn(surface, presence_gen)
        row = conn.execute(
            "SELECT status FROM system_notices WHERE id=? AND agent_id=?",
            (notice_id, agent_id),
        ).fetchone()
        if row is None:
            raise LookupError(f"no notice {notice_id}")
        if row["status"] == DONE:
            return False
        conn.execute(
            "UPDATE system_notices SET status=?, acked_surface=?, acked_gen=?, acked_at=? "
            "WHERE id=? AND status=?",
            (DONE, surface, presence_gen, clock.now(), notice_id, PENDING),
        )
        return True


def count(conn: sqlite3.Connection, agent_id: str, status: str | None = None) -> int:
    if status is None:
        row = conn.execute(
            "SELECT COUNT(*) AS c FROM system_notices WHERE agent_id=?", (agent_id,)
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT COUNT(*) AS c FROM system_notices WHERE agent_id=? AND status=?",
            (agent_id, status),
        ).fetchone()
    return row["c"]
