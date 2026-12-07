"""Attention: which of Stark's updates may interrupt the operator, where, and how often.

The companion feed already holds every relevant update exactly once (companion.py). This
module decides what happens beyond the feed. An update either waits there until the
operator looks, or it may interrupt: the surface that holds presence speaks up or steps
into view. The runtime owns that decision, so every surface agrees, and it owns the
record that an interruption happened, so it happens once.

Rules, all checked in the runtime:

    N1  an update interrupts at most once, on any device, across reconnects, handoffs,
        and restarts
    N2  only the surface that holds presence may claim an interruption, and never while
        a jack is open
    N3  quiet wins: under quiet nothing new may interrupt, and nothing already waiting is
        claimed, whatever its priority
    N4  nothing is lost to any of this: every update stays unread in the feed until the
        operator acknowledges it
    N5  a stale update never interrupts: the offer lapses a fixed time after the update
        arrived, so a surface that connects hours later shows a count, not a recital

Priority is a pure function of the update's kind (classify.py already filtered what is
not worth showing at all):

    urgent   ci_failure, change_request, system    something broke or blocks Stark
    normal   everything else that reached the feed

The operator's mode is durable, one row per identity:

    all      every update may interrupt
    urgent   urgent updates may interrupt; the rest wait (the default)
    quiet    nothing interrupts

A timed quiet (quiet_for_s) lays a deadline over the standing mode; it ends on schedule
across restarts because the deadline is an absolute time.

The decision is made once, inside the transaction that inserts the update, and stored on
its row. A replayed delivery keeps the first decision (INSERT OR IGNORE), so a crash
never turns a waiting update into an interruption or the reverse.

A surface learns of an offer from the feed (`interrupt: true`) and claims it with
announce(), fenced by presence in the claim's own transaction. Only what the claim
returns may be spoken. The claim commits before any sound, so a surface that dies after
claiming loses that one interruption and never repeats it; the update is still unread.

Setting the mode needs only the owner lease, like the loadout: any authenticated surface
may quiet Stark. Acknowledging and announcing act as Stark's body and need presence.

Crash point, fired through the supervisor's crash hook:

    N1_after_announce   the claim is durable; the surface never heard the answer
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass

from gameshark.clock import Clock
from gameshark.lease import LeaseManager
from gameshark.store import write_txn

URGENT, NORMAL = "urgent", "normal"
ALL, URGENT_ONLY, QUIET = "all", "urgent", "quiet"
MODES = (ALL, URGENT_ONLY, QUIET)
DEFAULT_MODE = URGENT_ONLY
INTERRUPT, WAIT = "interrupt", "wait"

URGENT_KINDS = frozenset({"ci_failure", "change_request", "system"})
INTERRUPT_TTL_S = 900.0             # N5: how long an update stays worth interrupting for
MAX_QUIET_S = 7 * 24 * 3600.0
FEED_LIMIT = 50                     # items per view; the counts are always complete
MAX_IDS = 100


def priority_of(kind: str) -> str:
    return URGENT if kind in URGENT_KINDS else NORMAL


@dataclass(frozen=True)
class Attention:
    mode: str                       # the standing mode
    quiet_until: float | None       # a timed quiet still in force, else None
    effective: str                  # what applies at the time of reading
    replayed: bool = False

    def view(self) -> dict:
        """The wire shape surfaces render."""
        return {"mode": self.mode, "effective": self.effective,
                "quiet_until": self.quiet_until}


@dataclass(frozen=True)
class Decision:
    priority: str
    attention: str                  # interrupt | wait
    quiet: bool                     # decided under quiet: not even a banner
    announce_by: float | None       # the offer lapses at this time


def current(conn: sqlite3.Connection, agent_id: str, now: float,
            replayed: bool = False) -> Attention:
    row = conn.execute("SELECT mode, quiet_until FROM attention WHERE agent_id=?",
                       (agent_id,)).fetchone()
    mode = row["mode"] if row is not None else DEFAULT_MODE
    until = row["quiet_until"] if row is not None else None
    timed = until is not None and now < until
    return Attention(mode, until if timed else None, QUIET if timed else mode, replayed)


def decide_in_txn(conn: sqlite3.Connection, agent_id: str, kind: str, now: float) -> Decision:
    """Decide one new update's priority and whether it may interrupt. Call inside the
    transaction that inserts it, so the decision and the row are one write."""
    priority = priority_of(kind)
    effective = current(conn, agent_id, now).effective
    may = effective == ALL or (effective == URGENT_ONLY and priority == URGENT)
    return Decision(priority, INTERRUPT if may else WAIT, effective == QUIET,
                    now + INTERRUPT_TTL_S if may else None)


class AttentionStore:
    def __init__(self, conn: sqlite3.Connection, agent_id: str, lease: LeaseManager,
                 generation: int, presence, clock: Clock,
                 crash: Callable[[str], None] | None = None) -> None:
        self.conn = conn
        self.agent_id = agent_id
        self.lease = lease
        self.generation = generation
        self.presence = presence            # PresenceManager, or None without presence
        self.clock = clock
        self._crash = crash or (lambda _label: None)

    # ------------------------------------------------------------------ mode
    def current(self) -> Attention:
        return current(self.conn, self.agent_id, self.clock.now())

    def set(self, surface: str, op_id: str, mode: str | None = None,
            quiet_for_s: float | None = None) -> Attention:
        """Set the standing mode, or lay a timed quiet over it. Exactly one of the two.

        A mode also ends any timed quiet. Any authenticated surface may call this,
        whoever holds presence. A resend of op_id changes nothing and returns the
        current setting; a reused op_id with another request is refused.
        """
        if (mode is None) == (quiet_for_s is None):
            raise ValueError("give exactly one of mode and quiet_for_s")
        if mode is not None and mode not in MODES:
            raise ValueError(f"mode must be one of {list(MODES)}")
        if quiet_for_s is not None and (
                isinstance(quiet_for_s, bool) or not isinstance(quiet_for_s, int | float)
                or not 0 < quiet_for_s <= MAX_QUIET_S):
            raise ValueError(f"quiet_for_s must be a number of seconds up to {MAX_QUIET_S:.0f}")
        request = json.dumps({"mode": mode, "quiet_for_s": quiet_for_s}, sort_keys=True)
        now = self.clock.now()
        with write_txn(self.conn):
            self.lease.guard_in_txn(self.generation)
            seen = self.conn.execute(
                "SELECT request FROM attention_ops WHERE agent_id=? AND op_id=?",
                (self.agent_id, op_id)).fetchone()
            if seen is not None:
                if seen["request"] != request:
                    raise ValueError(f"op {op_id} was already used for another setting")
                return current(self.conn, self.agent_id, now, replayed=True)
            row = self.conn.execute("SELECT mode FROM attention WHERE agent_id=?",
                                    (self.agent_id,)).fetchone()
            standing = mode or (row["mode"] if row is not None else DEFAULT_MODE)
            until = now + quiet_for_s if quiet_for_s is not None else None
            self.conn.execute(
                "INSERT INTO attention(agent_id, mode, quiet_until, surface, updated, "
                "generation) VALUES(?,?,?,?,?,?) ON CONFLICT(agent_id) DO UPDATE SET "
                "mode=excluded.mode, quiet_until=excluded.quiet_until, "
                "surface=excluded.surface, updated=excluded.updated, "
                "generation=excluded.generation",
                (self.agent_id, standing, until, surface, now, self.generation))
            self.conn.execute(
                "INSERT INTO attention_ops(agent_id, op_id, request, surface, created) "
                "VALUES(?,?,?,?,?)", (self.agent_id, op_id, request, surface, now))
            out = current(self.conn, self.agent_id, now)
        self._crash("N0_after_attention_write")
        return out

    # ------------------------------------------------------------------ feed
    def _item(self, r: sqlite3.Row, now: float) -> dict:
        unread, announced = r["read_at"] is None, r["announced_at"] is not None
        offered = (r["attention"] == INTERRUPT and unread and not announced
                   and r["announce_by"] is not None and now < r["announce_by"])
        return {"id": r["id"], "kind": r["kind"],
                "priority": r["priority"] or priority_of(r["kind"]),
                "repo": r["repo"], "pr": r["pr"], "summary": r["summary"],
                "reason": r["reason"], "url": r["url"], "created": r["created"],
                "read": not unread, "announced": announced, "interrupt": offered}

    def items(self, include_read: bool = False, limit: int = FEED_LIMIT) -> list[dict]:
        """The newest updates, oldest first. Unread only unless include_read."""
        where = "" if include_read else "WHERE read_at IS NULL "
        rows = self.conn.execute(
            f"SELECT rowid AS id, * FROM notifications {where}"
            "ORDER BY created DESC, op_key DESC LIMIT ?", (limit,)).fetchall()
        now = self.clock.now()
        return [self._item(r, now) for r in reversed(rows)]

    def counts(self) -> dict:
        unread = self.conn.execute(
            "SELECT COUNT(*) FROM notifications WHERE read_at IS NULL").fetchone()[0]
        marks = ",".join("?" for _ in URGENT_KINDS)
        urgent = self.conn.execute(
            "SELECT COUNT(*) FROM notifications WHERE read_at IS NULL AND "
            f"COALESCE(priority, CASE WHEN kind IN ({marks}) THEN 'urgent' ELSE 'normal' END)"
            "='urgent'", tuple(sorted(URGENT_KINDS))).fetchone()[0]
        return {"unread": unread, "urgent": urgent}

    def view(self, include_read: bool = False) -> dict:
        """Everything a surface renders: counts, the newest items, and the mode."""
        return {**self.counts(), "items": self.items(include_read),
                "attention": self.current().view()}

    # ------------------------------------------------------------------ presence fenced
    def _guard_surface(self, surface: str, presence_gen: int) -> None:
        if self.presence is None:
            raise ValueError("presence is not enabled")
        self.presence.guard_surface_in_txn(surface, presence_gen)

    @staticmethod
    def _check_ids(ids: list[int]) -> list[int]:
        if not ids or len(ids) > MAX_IDS or any(
                isinstance(i, bool) or not isinstance(i, int) or i < 1 for i in ids):
            raise ValueError(f"ids must be 1 to {MAX_IDS} positive integers")
        return sorted(set(ids))

    def ack(self, surface: str, presence_gen: int, ids: list[int] | None = None) -> int:
        """Mark updates read: the given ids, or everything unread for None. The operator
        looked, on the surface that is Stark's body. Repeating it changes nothing."""
        ids = None if ids is None else self._check_ids(ids)
        now = self.clock.now()
        with write_txn(self.conn):
            self.lease.guard_in_txn(self.generation)
            self._guard_surface(surface, presence_gen)
            if ids is None:
                cur = self.conn.execute(
                    "UPDATE notifications SET read_at=? WHERE read_at IS NULL", (now,))
            else:
                marks = ",".join("?" for _ in ids)
                cur = self.conn.execute(
                    f"UPDATE notifications SET read_at=? WHERE read_at IS NULL AND "
                    f"rowid IN ({marks})", (now, *ids))
            return cur.rowcount

    def announce(self, surface: str, presence_gen: int, op_id: str,
                 ids: list[int]) -> tuple[list[int], bool]:
        """Claim the right to interrupt for ids. Return (claimed ids, replayed).

        Only the holder at its generation is answered. It may speak exactly the ids
        returned: those still offered (may interrupt, unread, unclaimed, not lapsed) at a
        moment when no jack is open and the mode is not quiet. A resend of op_id from the
        same surface returns its first answer and claims nothing new.
        """
        ids = self._check_ids(ids)
        tag = f"{surface}:{op_id}"
        now = self.clock.now()
        with write_txn(self.conn):
            self.lease.guard_in_txn(self.generation)
            self._guard_surface(surface, presence_gen)
            prior = [r[0] for r in self.conn.execute(
                "SELECT rowid FROM notifications WHERE announced_op=? ORDER BY rowid", (tag,))]
            if prior:
                return prior, True
            if (self.presence.open_handoff() is not None
                    or current(self.conn, self.agent_id, now).effective == QUIET):
                return [], False
            marks = ",".join("?" for _ in ids)
            claimed = [r[0] for r in self.conn.execute(
                f"SELECT rowid FROM notifications WHERE rowid IN ({marks}) AND "
                "attention=? AND read_at IS NULL AND announced_at IS NULL AND "
                "announce_by > ? ORDER BY rowid", (*ids, INTERRUPT, now))]
            if claimed:
                marks = ",".join("?" for _ in claimed)
                self.conn.execute(
                    "UPDATE notifications SET announced_at=?, announced_surface=?, "
                    f"announced_gen=?, announced_op=? WHERE rowid IN ({marks})",
                    (now, surface, presence_gen, tag, *claimed))
        self._crash("N1_after_announce")
        return claimed, False


__all__ = ["ALL", "DEFAULT_MODE", "INTERRUPT", "INTERRUPT_TTL_S", "MAX_QUIET_S", "MODES",
           "NORMAL", "QUIET", "URGENT", "URGENT_KINDS", "URGENT_ONLY", "WAIT", "Attention",
           "AttentionStore", "Decision", "current", "decide_in_txn", "priority_of"]
