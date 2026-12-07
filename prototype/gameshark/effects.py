"""Durable effect journal: the exactly once consequence core.

Every consequential external action is wrapped. Intent is journaled before the effect
(invariant I3), outcome after (I4, I7). On restart, pending rows reconcile through a
remote probe.

Correctness rule (review issue 1): a missing probe result is never read as proof the
action did not run. A probe returns one of three outcomes:

- FOUND(id): the action is confirmed landed.
- ABSENT: the action is confirmed not landed. Trust this only when the destination is
  authoritative and consistent.
- UNKNOWN: the destination cannot confirm. The runtime refuses to guess; the effect
  blocks and the responsibility escalates. UNKNOWN is never a refusal and never a
  dead letter.

A destination rejection is EffectRefused. A definitive rejection, or N consecutive
rejections, moves the row to dead_letter. A transient EffectUnavailable resets that
streak and leaves the row pending. N defaults to DEFAULT_REFUSAL_LIMIT.

A revoked required grant takes the same dead_letter state and is not a destination
answer. The grants row is read in the same fenced transaction that writes the dead
letter, and that path does not probe or dispatch. A grant that is effective at the
read may be dispatched. A grant restored after the dead letter does not reopen it.

An operator resolves a blocked or dead-lettered row with landed, retry, or abandon.
The choice, the lease owner, the time, and the note commit in the same fenced
transaction as the state change. Repeating that choice is a no-op. A different choice
while that outcome still stands is refused. Resolving anything else is refused.

Safe dispatch on ABSENT is sound only because the destination deduplicates by operation
id, or answers a lookup that reads its own writes. The journal does not claim universal
exactly once external execution; see README proven-vs-unproven.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum

from gameshark.clock import Clock
from gameshark.errors import (
    AmbiguousEffect,
    BlockedEffect,
    DeadLetterEffect,
    EffectRefused,
    EffectUnavailable,
    ResolveRejected,
)
from gameshark.lease import LeaseManager
from gameshark.store import write_txn

# A destination that keeps refusing gives up after this many consecutive rejections.
# A definitive rejection dead-letters on the first one. Transient failures never count.
DEFAULT_REFUSAL_LIMIT = 3

LANDED, RETRY, ABANDON = "landed", "retry", "abandon"
CHOICES = frozenset({LANDED, RETRY, ABANDON})
RESOLVABLE = frozenset({"blocked", "dead_letter"})
# Status a committed choice still occupies. A later block or dead letter is a new episode.
HELD = {
    LANDED: frozenset({"done"}),
    ABANDON: frozenset({"abandoned"}),
    RETRY: frozenset({"pending", "done"}),
}
# An intent written before closes_responsibility existed still names one of these duties,
# and that one effect is what completes the duty.
ONE_SHOT_DUTY = frozenset({"pr-review", "webhook-delivery", "assistant"})


class ProbeKind(Enum):
    FOUND = "found"
    ABSENT = "absent"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ProbeResult:
    kind: ProbeKind
    external_id: str | None = None

    @staticmethod
    def found(external_id: str) -> ProbeResult:
        return ProbeResult(ProbeKind.FOUND, external_id)

    @staticmethod
    def absent() -> ProbeResult:
        return ProbeResult(ProbeKind.ABSENT, None)

    @staticmethod
    def unknown() -> ProbeResult:
        return ProbeResult(ProbeKind.UNKNOWN, None)


@dataclass
class Effect:
    key: str                              # stable operation id, the dedup anchor everywhere
    intent: dict
    required_cap: str                     # capability the supervisor checks before dispatch
    adapter: str
    do: Callable[[int], str]              # performs the external action under a fence, returns id
    probe: Callable[[], ProbeResult]      # reports FOUND / ABSENT / UNKNOWN


def list_effects(conn: sqlite3.Connection, agent_id: str, *,
                 blocked_only: bool = False) -> list[sqlite3.Row]:
    """Effect rows for an agent, oldest first. blocked_only is blocked and dead_letter."""
    sql = "SELECT * FROM effects WHERE agent_id=?"
    if blocked_only:
        sql += " AND status IN ('blocked', 'dead_letter')"
    sql += " ORDER BY created"
    return conn.execute(sql, (agent_id,)).fetchall()


class EffectJournal:
    def __init__(
        self,
        conn: sqlite3.Connection,
        agent_id: str,
        lease: LeaseManager,
        generation: int,
        clock: Clock,
        crash: Callable[[str], None] | None = None,
        refusal_limit: int = DEFAULT_REFUSAL_LIMIT,
    ) -> None:
        if refusal_limit < 1:
            raise ValueError("refusal_limit must be at least 1")
        self.conn = conn
        self.agent_id = agent_id
        self.lease = lease
        self.generation = generation
        self.clock = clock
        self.refusal_limit = refusal_limit
        self._crash = crash or (lambda _label: None)
        # During recover, reconcile runs before replay. A key reconciled this pass must
        # not be sent or counted again when that replay calls perform_once. Live redelivery
        # is a later pass and is not suppressed. The supervisor clears both at the end.
        self.recovering = False
        self.attempted: set[str] = set()

    def _get(self, key: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM effects WHERE key=?", (key,)).fetchone()

    def _write(self, key: str, status: str, intent: dict, external_id: str | None) -> None:
        """Guarded atomic upsert of one effect row (fencing enforced here)."""
        now = self.clock.now()
        with write_txn(self.conn):
            self.lease.guard_in_txn(self.generation)
            exists = self.conn.execute("SELECT key FROM effects WHERE key=?", (key,)).fetchone()
            if exists is None:
                self.conn.execute(
                    "INSERT INTO effects(key, agent_id, generation, status, external_id, "
                    "intent, created, updated) VALUES(?,?,?,?,?,?,?,?)",
                    (key, self.agent_id, self.generation, status, external_id,
                     json.dumps(intent), now, now),
                )
            else:
                self.conn.execute(
                    "UPDATE effects SET status=?, external_id=COALESCE(?, external_id), "
                    "generation=?, updated=? WHERE key=?",
                    (status, external_id, self.generation, now, key),
                )
            # A retry leaves the inbox event dead so a process without this adapter cannot
            # replay it. Once the effect actually completes, that escalation is over.
            if status == "done":
                self._ack_inbox(intent)
                self._responsibility(intent, "done", "done", now)

    def perform_once(self, eff: Effect, *, adapter: str) -> str:
        """Perform a consequential effect at most once in observable consequence.

        adapter is the supervisor's adapter, the one that owns this emit. The grant
        check uses that name. A name carried on the effect does not choose the grant.
        """
        self._crash("A_before_intent")

        prior = self._get(eff.key)
        if prior is not None:
            if prior["status"] == "done":
                return prior["external_id"]            # already done, suppress duplicate
            if prior["status"] == "abandoned":
                raise BlockedEffect(f"effect {eff.key} was abandoned and will not be dispatched")
            if prior["status"] in ("blocked", "dead_letter"):
                raise BlockedEffect(f"effect {eff.key} is {prior['status']} and needs resolution")
            if self.recovering and prior["status"] == "pending" and eff.key in self.attempted:
                # Reconcile already tried this recovery. Do not send, and do not count again.
                raise EffectUnavailable(f"effect {eff.key} already attempted this recovery")

        self._refuse_if_revoked(eff, adapter)
        # Checkpoint intent before any external action (I3). A revoked grant never
        # reaches this write: it is already dead_letter.
        self._write(eff.key, "pending", eff.intent, None)
        self._crash("B_after_intent")

        external_id = self._reconcile_or_dispatch(eff, adapter)

        # Checkpoint outcome (I4, I7).
        self._write(eff.key, "done", eff.intent, external_id)
        self._crash("D_after_done")
        return external_id

    def _reconcile_or_dispatch(self, eff: Effect, adapter: str) -> str:
        # The grant is read again here, after the pending checkpoint, so a revoke that
        # committed in between is still not sent. adapter is the supervisor's adapter.
        self._refuse_if_revoked(eff, adapter)
        try:
            result = eff.probe()
        except EffectUnavailable:
            self._mark_attempt(eff.key)
            self._clear_streak(eff.key)
            raise
        if result.kind is ProbeKind.FOUND:
            return result.external_id                  # already landed, adopt its id
        if result.kind is ProbeKind.UNKNOWN:
            # Ambiguous: block. Do not touch the refusal streak and do not dead-letter.
            self._write(eff.key, "blocked", eff.intent, None)
            raise AmbiguousEffect(f"effect {eff.key} unreconcilable; blocked for escalation")
        # ABSENT: dispatch under the current fence; destination idempotency makes a
        # duplicate dispatch a no op. One more read so a revoke after the probe is
        # not followed by a send.
        self._refuse_if_revoked(eff, adapter)
        try:
            external_id = eff.do(self.generation)
        except AmbiguousEffect:
            # The destination answered but the outcome cannot be classified (a redirect).
            # Block. Do not touch the refusal streak and do not dead-letter.
            self._write(eff.key, "blocked", eff.intent, None)
            raise
        except EffectRefused as exc:
            self._mark_attempt(eff.key)
            self._record_refusal(eff, exc)
            raise
        except EffectUnavailable:
            self._mark_attempt(eff.key)
            self._clear_streak(eff.key)
            raise
        self._crash("C_after_remote")
        return external_id

    def _mark_attempt(self, key: str) -> None:
        if self.recovering:
            self.attempted.add(key)

    def _clear_streak(self, key: str) -> None:
        """A transient failure breaks the consecutive-refusal streak. No-op at zero."""
        row = self._get(key)
        if row is None or row["refusal_count"] == 0:
            return
        now = self.clock.now()
        with write_txn(self.conn):
            self.lease.guard_in_txn(self.generation)
            self.conn.execute(
                "UPDATE effects SET refusal_count=0, updated=? WHERE key=? AND status='pending'",
                (now, key),
            )

    def _record_refusal(self, eff: Effect, exc: EffectRefused) -> None:
        """Count one rejection. Dead-letter on a definitive rejection or at the limit.

        The count and the status commit together. Under the limit the row stays pending
        and the refusal propagates as EffectRefused so the event retries.
        """
        now = self.clock.now()
        dead = False
        with write_txn(self.conn):
            self.lease.guard_in_txn(self.generation)
            row = self.conn.execute(
                "SELECT refusal_count, intent FROM effects WHERE key=?", (eff.key,)
            ).fetchone()
            count = int(row["refusal_count"]) + 1
            dead = bool(exc.definitive or count >= self.refusal_limit)
            self.conn.execute(
                "UPDATE effects SET status=?, refusal_count=?, updated=? WHERE key=?",
                ("dead_letter" if dead else "pending", count, now, eff.key),
            )
            if dead:
                self._responsibility(json.loads(row["intent"]), "blocked", "dead_letter", now)
        if dead:
            raise DeadLetterEffect(f"effect {eff.key} refused by its destination")

    def owns_duty(self, intent: dict) -> bool:
        """Whether this effect is what completes its responsibility.

        The flag wins when the intent carries it. An older intent does not: the duty
        kind decides, and only a one-shot duty ends with the effect. A recurring duty
        does not.
        """
        if "closes_responsibility" in intent:
            return bool(intent["closes_responsibility"])
        rid = intent.get("responsibility_id")
        if not rid:
            return False
        row = self.conn.execute(
            "SELECT kind FROM responsibilities WHERE id=? AND agent_id=?",
            (rid, self.agent_id),
        ).fetchone()
        return row is not None and row["kind"] in ONE_SHOT_DUTY

    def _responsibility(self, intent: dict, state: str, checkpoint: str, now: float) -> None:
        """Update the duty this effect owns. Call inside the open write transaction.

        A recurring duty (one move inside a standing responsibility) must not end
        because one of its effects did.
        """
        if not self.owns_duty(intent):
            return
        rid = intent.get("responsibility_id")
        if not rid:
            return
        self.conn.execute(
            "UPDATE responsibilities SET state=?, checkpoint=?, updated=? "
            "WHERE id=? AND agent_id=?",
            (state, checkpoint, now, rid, self.agent_id),
        )

    def _clear_waiting_duty(self, key: str, intent: dict, checkpoint: str, now: float) -> None:
        """Return a blocked recurring duty to active. Call inside the open write transaction.

        The effect does not own the duty, but the duty is blocked and no other blocked
        or dead-lettered effect names it, so leaving it blocked would hang the duty
        after this resolution.
        """
        if self.owns_duty(intent):
            return
        rid = intent.get("responsibility_id")
        if not rid:
            return
        row = self.conn.execute(
            "SELECT state FROM responsibilities WHERE id=? AND agent_id=?",
            (rid, self.agent_id),
        ).fetchone()
        if row is None or row["state"] != "blocked":
            return
        others = self.conn.execute(
            "SELECT intent FROM effects WHERE agent_id=? AND key!=? "
            "AND status IN ('blocked', 'dead_letter')",
            (self.agent_id, key),
        ).fetchall()
        for other in others:
            if json.loads(other["intent"]).get("responsibility_id") == rid:
                return
        self.conn.execute(
            "UPDATE responsibilities SET state='active', checkpoint=?, updated=? "
            "WHERE id=? AND agent_id=?",
            (checkpoint, now, rid, self.agent_id),
        )

    def _ack_inbox(self, intent: dict) -> None:
        """Mark the escalated inbox event acked. Call inside the open write transaction."""
        self._touch_inbox(intent, "acked", "dead")

    def _touch_inbox(self, intent: dict, new_status: str, old_status: str) -> None:
        """Move matching inbox rows from old_status to new_status. Inside the open txn.

        A current intent stores the event id. An older one does not: the event of this
        adapter, in old_status, whose payload is carried on the intent, is the same one.
        """
        event_id = intent.get("inbox_event_id")
        if event_id:
            self.conn.execute(
                "UPDATE events SET status=? WHERE event_id=? AND status=?",
                (new_status, event_id, old_status),
            )
            return
        adapter = intent.get("adapter")
        if not adapter:
            return
        rows = self.conn.execute(
            "SELECT event_id, payload FROM events WHERE adapter=? AND status=?",
            (adapter, old_status),
        ).fetchall()
        for row in rows:
            payload = json.loads(row["payload"])
            if payload and all(intent.get(k) == v for k, v in payload.items()):
                self.conn.execute(
                    "UPDATE events SET status=? WHERE event_id=? AND status=?",
                    (new_status, row["event_id"], old_status),
                )

    def _refuse_if_revoked(self, eff: Effect, adapter: str) -> None:
        """Dead-letter and raise when adapter's durable grant is not effective.

        One fenced transaction reads that adapter's grant and, only when it is revoked
        or absent, writes dead_letter. The effect's own adapter field is not the grant
        key. A grant restored before this read is left alone and the caller may dispatch.
        A grant restored after the commit does not reopen the row. No probe and no
        delivery. V_mid_revoke fires after that read and before the write, so a kill
        there commits nothing.
        """
        if self._dead_letter_if_revoked(eff, adapter):
            raise DeadLetterEffect(
                f"effect {eff.key} not sent; {adapter} {eff.required_cap} is revoked"
            )

    def _dead_letter_if_revoked(self, eff: Effect, adapter: str) -> bool:
        """Return True when the row is dead_letter because adapter's grant is not effective."""
        now = self.clock.now()
        with write_txn(self.conn):
            self.lease.guard_in_txn(self.generation)
            grant = self.conn.execute(
                "SELECT granted FROM grants WHERE agent_id=? AND adapter=? AND cap=?",
                (self.agent_id, adapter, eff.required_cap),
            ).fetchone()
            if grant is not None and int(grant["granted"]) == 1:
                return False
            row = self.conn.execute(
                "SELECT status, intent FROM effects WHERE key=?", (eff.key,)
            ).fetchone()
            if row is not None and row["status"] != "pending":
                # done, blocked, dead_letter, abandoned: nothing to send.
                return True
            # The grant read above is the detection. The write below is the state change.
            # V_mid_revoke is between them, so a kill commits neither the row nor the event.
            self._crash("V_mid_revoke")
            if row is None:
                self.conn.execute(
                    "INSERT INTO effects(key, agent_id, generation, status, external_id, "
                    "intent, created, updated) VALUES(?,?,?,?,?,?,?,?)",
                    (eff.key, self.agent_id, self.generation, "dead_letter", None,
                     json.dumps(eff.intent), now, now),
                )
                intent = eff.intent
            else:
                self.conn.execute(
                    "UPDATE effects SET status='dead_letter', generation=?, updated=? "
                    "WHERE key=? AND status='pending'",
                    (self.generation, now, eff.key),
                )
                intent = json.loads(row["intent"])
            self._responsibility(intent, "blocked", "dead_letter", now)
            self._touch_inbox(intent, "dead", "pending")
        return True

    def resolve(self, key: str, choice: str, who: str, note: str | None = None) -> str:
        """Apply one operator resolution. Return 'applied' or 'noop'.

        One fenced transaction. A stale generation raises FencedError and commits nothing.
        No external call: landed records the operator's assertion, abandon retires the
        effect, and retry only arms the row for the normal checkpoint-before-effect path.
        """
        if choice not in CHOICES:
            raise ResolveRejected(f"unknown resolution {choice}")
        if not who:
            raise ResolveRejected("resolution needs the lease owner")
        note = note or None
        with write_txn(self.conn):
            self.lease.guard_in_txn(self.generation)
            row = self.conn.execute("SELECT * FROM effects WHERE key=?", (key,)).fetchone()
            if row is None or row["agent_id"] != self.agent_id:
                raise ResolveRejected(f"no effect {key}")
            prior, status = row["resolution"], row["status"]
            if prior == choice and status in HELD[choice]:
                return "noop"
            if prior is not None and prior != choice and status not in RESOLVABLE:
                raise ResolveRejected(f"effect {key} was already resolved {prior}")
            if status not in RESOLVABLE:
                raise ResolveRejected(f"effect {key} is {status}, not blocked or dead_letter")
            now = self.clock.now()
            new_status = {LANDED: "done", ABANDON: "abandoned", RETRY: "pending"}[choice]
            self.conn.execute(
                "UPDATE effects SET status=?, resolution=?, resolved_by=?, resolved_at=?, "
                "resolution_note=?, refusal_count=?, generation=?, updated=? WHERE key=?",
                (new_status, choice, who, now, note,
                 0 if choice == RETRY else row["refusal_count"],
                 self.generation, now, key),
            )
            intent = json.loads(row["intent"])
            if choice == RETRY:
                self._responsibility(intent, "active", "retry", now)
            elif choice == LANDED:
                self._responsibility(intent, "done", "landed", now)
                self._ack_inbox(intent)
            else:
                self._responsibility(intent, "done", "abandoned", now)
            self._clear_waiting_duty(key, intent, choice, now)
            # Kill here: the transaction has not committed, so recovery sees the old row.
            self._crash("R_mid_resolve")
        # Kill here: the resolution is durable and nothing has been dispatched.
        self._crash("R_after_resolve")
        return "applied"

    def reconcile(self, eff: Effect, *, adapter: str) -> str | None:
        """Drive one pending effect to a terminal state on recovery.

        adapter is the adapter named by the durable intent, the one this process loaded.
        Returns the external id if completed, or None if it blocked.
        """
        row = self._get(eff.key)
        if row is None or row["status"] == "done":
            return row["external_id"] if row else None
        if row["status"] in ("blocked", "dead_letter", "abandoned"):
            return None
        try:
            external_id = self._reconcile_or_dispatch(eff, adapter)
        except AmbiguousEffect:
            return None
        self._write(eff.key, "done", eff.intent, external_id)
        return external_id

    def pending(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM effects WHERE agent_id=? AND status='pending'", (self.agent_id,)
        ).fetchall()

    def status(self, key: str) -> str | None:
        row = self._get(key)
        return row["status"] if row else None
