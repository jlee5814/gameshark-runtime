"""Proposals and operator approval (Phase 5A).

A proposal is one request to use a slotted chip once. A deterministic rule files it from
a durable update; the model can neither file nor read one. The operator approves or
declines it from the surface that holds Stark, and an approved proposal runs once through
the effect journal. Design: architecture/stark-approvals.md.

Invariants this module owns:

    A1  no approval, no effect: only approve moves a proposal toward the journal, and
        the chips adapter refuses anything else
    A2  one decision: a resend of op_id returns the first answer; any other decision
        on a decided proposal is refused
    A3  only where Stark is: a surface decides only as the holder of presence at the
        current generation, with no jack open
    A4  what was approved is what runs: chip, scope, and params never change, and a
        decision must carry their digest
    A5  approval is perishable: an undecided proposal expires, and an approved one is
        checked against the world before it is sent
    A6  revocation wins: an unslotted chip withdraws what was not sent, and the journal
        reads the grant again at dispatch
    A7  at most once per proposal: one effect key per proposal, for good

After approval the journal is the authority. A proposal's state follows its effect row:
pending means try, done means done, blocked and dead_letter wait for the operator's
`stark effects resolve`, and abandoned is the operator's no. Nothing here sends, probes,
or retries on its own judgment.

Proposals are their own durable queue. pump() is a pure function of the tables, so a
crash at any point is recovered by calling it again.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from gameshark.authz import GrantStore
from gameshark.chips import (
    ADAPTER,
    ChipRegistry,
    ChipsAdapter,
    canonical,
    cap,
    digest,
    effect_key,
)
from gameshark.clock import Clock
from gameshark.errors import (
    AmbiguousEffect,
    BlockedEffect,
    DeadLetterEffect,
    EffectUnavailable,
    StaleFenceRejected,
)
from gameshark.lease import LeaseManager
from gameshark.presence import PresenceManager
from gameshark.store import write_txn

PROPOSAL_TTL_S = 30 * 60.0
CHIP_MISSING_RETRY_S = 60.0
LIST_LIMIT = 50
APPROVE, DECLINE = "approve", "decline"
DECISIONS = frozenset({APPROVE, DECLINE})
CLI = "cli"                               # the operator CLI, recorded as the decider
# States the pump still has work for, or that wait on the operator's resolve.
ACTIVE = ("approved", "running", "blocked", "dead_letter")
TERMINAL = frozenset({"declined", "expired", "withdrawn", "stale", "done", "abandoned"})


class ProposalError(Exception):
    """A typed refusal. code is the wire error; nothing was changed unless noted."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code


@dataclass(frozen=True)
class Rule:
    """Which update prompts which chip. params maps the update's row to the chip's
    typed parameters, or None when this update should prompt nothing."""

    kind: str
    chip: str
    params: Callable[[sqlite3.Row], dict | None]


class ApprovalStore:
    def __init__(
        self,
        conn: sqlite3.Connection,
        agent_id: str,
        identity_uuid: str,
        lease: LeaseManager,
        generation: int,
        presence: PresenceManager | None,
        grants: GrantStore,
        chips: ChipRegistry,
        clock: Clock,
        rules: Sequence[Rule] = (),
        ttl_s: float = PROPOSAL_TTL_S,
        crash: Callable[[str], None] | None = None,
    ) -> None:
        if ttl_s <= 0:
            raise ValueError("ttl_s must be positive")
        self.conn = conn
        self.agent_id = agent_id
        self.identity_uuid = identity_uuid
        self.lease = lease
        self.generation = generation
        self.presence = presence
        self.grants = grants
        self.chips = chips
        self.clock = clock
        self.rules = tuple(rules)
        self.ttl_s = ttl_s
        self._crash = crash or (lambda _label: None)
        # When a proposal may next be tried. Memory only: after a restart everything is
        # due, and the journal reconciles before it sends.
        self._retry_at: dict[int, float] = {}

    # ------------------------------------------------------------------ slots
    def slot(self, chip: str, scope: str) -> None:
        """Let chip be proposed and used for scope. Explicit, durable, and narrow."""
        if self.chips.find(chip) is None:
            raise ProposalError("unknown_chip", f"no chip named {chip}")
        self.grants.grant(ADAPTER, cap(chip, scope))

    def unslot(self, chip: str, scope: str) -> list[int]:
        """Revoke the slot and withdraw every use of it that has not been journaled.

        A use already running is the journal's: its next dispatch reads the revoked
        grant and dead-letters without sending (A6).
        """
        self.grants.revoke(ADAPTER, cap(chip, scope))
        return self._withdraw_unslotted()

    def slotted(self, chip: str, scope: str) -> bool:
        return self.grants.effective(ADAPTER, cap(chip, scope))

    def slots(self) -> list[tuple[str, str]]:
        rows = self.conn.execute(
            "SELECT cap FROM grants WHERE agent_id=? AND adapter=? AND granted=1 ORDER BY cap",
            (self.agent_id, ADAPTER)).fetchall()
        return [tuple(r["cap"].split("@", 1)) for r in rows if "@" in r["cap"]]

    def _slot_since(self, chip: str, scope: str) -> float | None:
        row = self.conn.execute(
            "SELECT granted, updated FROM grants WHERE agent_id=? AND adapter=? AND cap=?",
            (self.agent_id, ADAPTER, cap(chip, scope))).fetchone()
        return float(row["updated"]) if row and row["granted"] == 1 else None

    # ------------------------------------------------------------------ filing
    def propose(self, chip: str, scope: str, params: dict, op_key: str,
                update_key: str | None = None) -> int | None:
        """File one proposal. Returns its id, or None when op_key already filed one.

        Refused unless the chip is loaded, slotted for scope, and accepts params.
        """
        impl = self.chips.find(chip)
        if impl is None:
            raise ProposalError("unknown_chip", f"no chip named {chip}")
        try:
            clean = impl.validate(dict(params))
            text = canonical(clean)
            want = cap(chip, scope)
        except ValueError as exc:
            raise ProposalError("bad_params", str(exc)) from None
        now = self.clock.now()
        with write_txn(self.conn):
            self.lease.guard_in_txn(self.generation)
            if not self.grants.effective(ADAPTER, want):
                raise ProposalError("not_slotted", f"{chip} is not slotted for {scope}")
            cur = self.conn.execute(
                "INSERT OR IGNORE INTO proposals(agent_id, op_key, chip, scope, params, "
                "digest, update_key, state, created, expires, updated) "
                "VALUES(?,?,?,?,?,?,?,'proposed',?,?,?)",
                (self.agent_id, op_key, chip, scope, text, digest(chip, scope, clean),
                 update_key, now, now + self.ttl_s, now))
            filed = cur.lastrowid if cur.rowcount == 1 else None
        self._crash("P_after_propose")
        return filed

    def sweep(self) -> list[int]:
        """File what the rules owe for recent updates. Idempotent: the update's own key
        anchors the proposal, so a second sweep, a restart, or a replayed delivery files
        nothing more. Only updates newer than the slot count; a slot is not retroactive."""
        filed: list[int] = []
        now = self.clock.now()
        for rule in self.rules:
            if self.chips.find(rule.chip) is None:
                continue
            rows = self.conn.execute(
                "SELECT n.* FROM notifications n WHERE n.kind=? AND n.created>? "
                "AND NOT EXISTS (SELECT 1 FROM proposals p WHERE p.agent_id=? "
                "AND p.op_key=? || ':' || n.op_key) ORDER BY n.created, n.op_key",
                (rule.kind, now - self.ttl_s, self.agent_id, rule.chip)).fetchall()
            for note in rows:
                try:
                    since = self._slot_since(rule.chip, note["repo"])
                except ValueError:
                    continue
                if since is None or note["created"] < since:
                    continue
                params = rule.params(note)
                if params is None:
                    continue
                try:
                    pid = self.propose(rule.chip, note["repo"], params,
                                       f"{rule.chip}:{note['op_key']}", note["op_key"])
                except ProposalError:
                    continue                # this update prompts nothing; never retried loudly
                if pid is not None:
                    filed.append(pid)
        return filed

    # ------------------------------------------------------------------ reads
    def get(self, proposal_id: int) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM proposals WHERE id=? AND agent_id=?",
            (proposal_id, self.agent_id)).fetchone()

    def rows(self, open_only: bool = True) -> list[sqlite3.Row]:
        sql = "SELECT * FROM proposals WHERE agent_id=?"
        if open_only:
            sql += " AND state NOT IN ('declined','expired','withdrawn','stale','done','abandoned')"
        return self.conn.execute(sql + " ORDER BY id DESC LIMIT ?",
                                 (self.agent_id, LIST_LIMIT)).fetchall()[::-1]

    def item(self, row: sqlite3.Row) -> dict:
        """One proposal for a surface. Every word comes from the chip and typed fields."""
        chip = self.chips.find(row["chip"])
        params = json.loads(row["params"])
        return {
            "id": row["id"], "chip": row["chip"], "scope": row["scope"],
            "update_key": row["update_key"],
            "title": chip.title(params) if chip else row["chip"],
            "detail": chip.detail(params) if chip else "",
            "undo": chip.undo if chip else "",
            "digest": row["digest"], "state": row["state"],
            "created": row["created"], "expires": row["expires"],
            "decided_by": row["decided_by"], "outcome": row["outcome"],
        }

    def view(self) -> dict:
        waiting = self.conn.execute(
            "SELECT COUNT(*) AS c FROM proposals WHERE agent_id=? AND state='proposed'",
            (self.agent_id,)).fetchone()["c"]
        return {"open": waiting, "items": [self.item(r) for r in self.rows()]}

    # ------------------------------------------------------------------ decision
    def decide(self, surface: str, presence_gen: int, op_id: str, proposal_id: int,
               decision: str, seen_digest: str) -> tuple[str, bool]:
        """Approve or decline from the surface that holds Stark. Returns (state, replayed)."""
        if self.presence is None:
            raise ProposalError("no_presence", "this runtime serves no surfaces")
        return self._decide(surface, presence_gen, op_id, proposal_id, decision, seen_digest)

    def decide_as_operator(self, op_id: str, proposal_id: int,
                           decision: str) -> tuple[str, bool]:
        """Approve or decline from the operator CLI, which holds the database itself.

        No presence check and no digest: the CLI is the root that slots chips and revokes
        devices, and it names the proposal by id after listing it.
        """
        return self._decide(None, 0, op_id, proposal_id, decision, None)

    def _decide(self, surface: str | None, presence_gen: int, op_id: str, proposal_id: int,
                decision: str, seen_digest: str | None) -> tuple[str, bool]:
        if decision not in DECISIONS:
            raise ProposalError("bad_decision", "decision is approve or decline")
        if not op_id or len(op_id) > 128:
            raise ProposalError("bad_op", "op_id is 1 to 128 characters")
        now = self.clock.now()
        refused: ProposalError | None = None
        with write_txn(self.conn):
            self.lease.guard_in_txn(self.generation)
            prior = self.conn.execute(
                "SELECT * FROM proposal_ops WHERE agent_id=? AND op_id=?",
                (self.agent_id, op_id)).fetchone()
            if prior is not None:
                if (prior["proposal_id"], prior["decision"]) != (proposal_id, decision):
                    raise ProposalError("op_reused", "op_id already carried another decision")
                return prior["state"], True                       # A2: the first answer
            if surface is not None:
                assert self.presence is not None
                self.presence.guard_surface_in_txn(surface, presence_gen)       # A3
                if self.presence.open_handoff() is not None:
                    raise ProposalError("handoff_open", "a jack is in progress")
            row = self.conn.execute(
                "SELECT * FROM proposals WHERE id=? AND agent_id=?",
                (proposal_id, self.agent_id)).fetchone()
            if row is None:
                raise ProposalError("unknown_proposal", f"no proposal {proposal_id}")
            if row["state"] != "proposed":
                code = "already_decided" if row["decided_at"] is not None else row["state"]
                raise ProposalError(code, f"proposal {proposal_id} is {row['state']}")
            if seen_digest is not None and seen_digest != row["digest"]:
                raise ProposalError("changed", "the digest is not this proposal's")  # A4
            if now >= row["expires"]:
                self._move(proposal_id, ("proposed",), "expired", now, outcome="expired")
                refused = ProposalError("expired", f"proposal {proposal_id} expired")  # A5
            elif decision == APPROVE and not self.grants.effective(
                    ADAPTER, cap(row["chip"], row["scope"])):
                self._move(proposal_id, ("proposed",), "withdrawn", now, outcome="unslotted")
                refused = ProposalError("withdrawn", f"{row['chip']} is no longer slotted")
            else:
                state = "approved" if decision == APPROVE else "declined"
                self.conn.execute(
                    "UPDATE proposals SET state=?, decided_at=?, decided_by=?, decided_gen=?, "
                    "decided_op=?, updated=? WHERE id=? AND state='proposed'",
                    (state, now, surface or CLI, presence_gen if surface else None, op_id,
                     now, proposal_id))
                self.conn.execute(
                    "INSERT INTO proposal_ops(agent_id, op_id, proposal_id, decision, state, "
                    "created) VALUES(?,?,?,?,?,?)",
                    (self.agent_id, op_id, proposal_id, decision, state, now))
        if refused is not None:
            raise refused
        self._crash("P_after_decision")
        return state, False

    # ------------------------------------------------------------------ transitions
    def _move(self, proposal_id: int, from_states: Sequence[str], to: str, now: float,
              outcome: str | None = None, key: str | None = None) -> int:
        """One guarded state change inside the caller's transaction."""
        marks = ",".join("?" for _ in from_states)
        return self.conn.execute(
            f"UPDATE proposals SET state=?, outcome=COALESCE(?, outcome), "
            f"effect_key=COALESCE(?, effect_key), updated=? "
            f"WHERE id=? AND agent_id=? AND state IN ({marks})",
            (to, outcome, key, now, proposal_id, self.agent_id, *from_states)).rowcount

    def _set(self, proposal_id: int, from_states: Sequence[str], to: str,
             outcome: str | None = None, key: str | None = None) -> bool:
        with write_txn(self.conn):
            self.lease.guard_in_txn(self.generation)
            return self._move(proposal_id, from_states, to, self.clock.now(), outcome, key) == 1

    def _withdraw_unslotted(self) -> list[int]:
        gone: list[int] = []
        rows = self.conn.execute(
            "SELECT id, chip, scope FROM proposals WHERE agent_id=? "
            "AND state IN ('proposed','approved')", (self.agent_id,)).fetchall()
        stale = [r for r in rows
                 if not self.grants.effective(ADAPTER, cap(r["chip"], r["scope"]))]
        if not stale:
            return gone
        now = self.clock.now()
        with write_txn(self.conn):
            self.lease.guard_in_txn(self.generation)
            for r in stale:
                # Read the grant again inside the transaction: a slot restored meanwhile
                # keeps the proposal.
                if self.grants.effective(ADAPTER, cap(r["chip"], r["scope"])):
                    continue
                if self._move(r["id"], ("proposed", "approved"), "withdrawn", now,
                              outcome="unslotted"):
                    gone.append(r["id"])
        return gone

    def tick(self) -> list[tuple[int, str]]:
        """Expire what nobody decided and withdraw what lost its slot."""
        changed: list[tuple[int, str]] = []
        now = self.clock.now()
        due = self.conn.execute(
            "SELECT id FROM proposals WHERE agent_id=? AND state='proposed' AND expires<=?",
            (self.agent_id, now)).fetchall()
        if due:
            with write_txn(self.conn):
                self.lease.guard_in_txn(self.generation)
                for r in due:
                    if self._move(r["id"], ("proposed",), "expired", now, outcome="expired"):
                        changed.append((r["id"], "expired"))
        changed += [(pid, "withdrawn") for pid in self._withdraw_unslotted()]
        return changed

    # ------------------------------------------------------------------ execution
    def _effect_status(self, key: str) -> tuple[str | None, str | None]:
        row = self.conn.execute(
            "SELECT status, external_id FROM effects WHERE key=?", (key,)).fetchone()
        return (row["status"], row["external_id"]) if row else (None, None)

    def _defer(self, proposal_id: int, seconds: float) -> None:
        self._retry_at[proposal_id] = time.monotonic() + max(0.0, seconds)

    def pump(self, adapter: ChipsAdapter) -> list[tuple[int, str]]:
        """Advance every approved proposal as far as it can go now.

        Returns (id, new state) for each proposal that changed. Safe to call at any time,
        any number of times: each step is one guarded transaction or one journal call.
        """
        changed = self.tick()
        rows = self.conn.execute(
            f"SELECT * FROM proposals WHERE agent_id=? AND state IN "
            f"({','.join('?' for _ in ACTIVE)}) ORDER BY id",
            (self.agent_id, *ACTIVE)).fetchall()
        mono = time.monotonic()
        for row in rows:
            if self._retry_at.get(row["id"], 0.0) > mono:
                continue
            new = self._advance(row, adapter)
            if new != row["state"]:
                changed.append((row["id"], new))
            if new in TERMINAL:
                self._retry_at.pop(row["id"], None)
        return changed

    def _advance(self, row: sqlite3.Row, adapter: ChipsAdapter) -> str:
        pid, state = row["id"], row["state"]
        chip = self.chips.find(row["chip"])
        key = row["effect_key"] or effect_key(self.identity_uuid, pid)
        if state == "approved":
            if chip is None:
                self._defer(pid, CHIP_MISSING_RETRY_S)
                return state
            try:
                still = chip.applies(json.loads(row["params"]))                  # A5
            except EffectUnavailable as exc:
                self._defer(pid, exc.retry_after)
                return state
            if not still:
                self._set(pid, ("approved",), "stale", outcome="no longer applies")
                return "stale"
            if not self._set(pid, ("approved",), "running", key=key):
                return self.get(pid)["state"]             # withdrawn underneath us
            state = "running"
            self._crash("P_after_running")

        # From here the journal decides. Follow its row; act only on pending or absent.
        status, external_id = self._effect_status(key)
        if status == "done":
            return self._follow(pid, state, "done", external_id)
        if status in ("abandoned", "blocked", "dead_letter"):
            return self._follow(pid, state, status, None)
        if chip is None:
            self._defer(pid, CHIP_MISSING_RETRY_S)
            return self._follow(pid, state, "running", None)
        try:
            external_id = adapter.emit(row)
        except (AmbiguousEffect, BlockedEffect, DeadLetterEffect):
            status, _ = self._effect_status(key)
            return self._follow(pid, state, status or "blocked", None)
        except EffectUnavailable as exc:
            # An outage or a countable refusal: the effect stays pending and is tried again.
            self._defer(pid, exc.retry_after)
            return self._follow(pid, state, "running", None)
        except StaleFenceRejected:
            # A newer owner already delivered this operation. Its journal row decides.
            self._defer(pid, CHIP_MISSING_RETRY_S)
            return self._follow(pid, state, "running", None)
        return self._follow(pid, state, "done", external_id)

    def _follow(self, pid: int, state: str, to: str, outcome: str | None) -> str:
        if to != state or outcome is not None:
            self._set(pid, ACTIVE, to, outcome=outcome)
        return to
