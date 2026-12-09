"""Chips: typed actions Stark may take, one approved use at a time (Phase 5A).

A chip is code in this repository. It names what it does, validates its own parameters,
states how to undo it, and builds the journal's do and probe for one use. It is never
data and never model output: a proposal carries a chip's name and parameters, and the
runtime composes every word a surface shows from those typed fields.

A chip does nothing until the operator slots it for a scope (a repository). A slot is a
durable grant on the chips adapter, so removing it is a revocation: it survives restart
(I6), and the effect journal reads it again at dispatch (A6).

The adapter here is the only path from a proposal to the journal. It refuses to emit for
a proposal the operator has not approved (A1), and it rebuilds a journaled chip effect on
recovery the way every other adapter does. See architecture/stark-approvals.md.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from gameshark.adapters import AdapterContext
from gameshark.effects import Effect, ProbeResult
from gameshark.errors import EffectUnavailable

ADAPTER = "chips"
MAX_PARAMS_BYTES = 4096
MAX_SCOPE = 200
# A proposal the journal may be asked to act on. blocked and dead_letter are here because
# an operator retry returns their effect to pending, and the next pump dispatches it.
DISPATCHABLE = frozenset({"running", "blocked", "dead_letter"})


@dataclass(frozen=True)
class Prepared:
    """One use of a chip, ready for the journal."""

    do: Callable[[int], str]              # perform under a fence, return the external id
    probe: Callable[[], ProbeResult]      # FOUND, ABSENT, or UNKNOWN; never a guess


class Chip(Protocol):
    name: str
    undo: str                             # how the operator reverses one use, for the eye

    def validate(self, params: dict) -> dict:
        """Return the typed parameters, or raise ValueError. Nothing else is stored."""

    def title(self, params: dict) -> str:
        """One line a surface shows, composed from typed fields only."""

    def detail(self, params: dict) -> str: ...

    def applies(self, params: dict) -> bool:
        """Is the world still as it was when this was proposed? Read only.

        Raises EffectUnavailable when the destination cannot say right now.
        """

    def prepare(self, key: str, params: dict, fresh: bool) -> Prepared:
        """Build do and probe for the effect key. fresh: no intent was ever journaled
        for key, so no earlier process can have sent it."""


class ChipRegistry:
    def __init__(self, chips: tuple[Chip, ...] | list[Chip] = ()) -> None:
        self._chips: dict[str, Chip] = {}
        for chip in chips:
            self.register(chip)

    def register(self, chip: Chip) -> None:
        if not chip.name or "@" in chip.name or any(c.isspace() for c in chip.name):
            raise ValueError(f"bad chip name {chip.name!r}")
        self._chips[chip.name] = chip

    def find(self, name: str) -> Chip | None:
        return self._chips.get(name)

    def names(self) -> list[str]:
        return sorted(self._chips)


def check_scope(scope: str) -> str:
    if (not isinstance(scope, str) or not scope or len(scope) > MAX_SCOPE
            or any(c.isspace() or c == "@" for c in scope)):
        raise ValueError("a scope is one word without spaces, such as owner/name")
    return scope


def cap(chip: str, scope: str) -> str:
    """The capability one slot grants: this chip, for this scope, and nothing wider."""
    return f"{chip}@{check_scope(scope)}"


def canonical(params: dict) -> str:
    text = json.dumps(params, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    if len(text.encode()) > MAX_PARAMS_BYTES:
        raise ValueError("parameters are too large")
    return text


def digest(chip: str, scope: str, params: dict) -> str:
    """What the operator approves. A surface echoes it, so approving one thing can never
    run another (A4)."""
    body = json.dumps({"chip": chip, "scope": scope, "params": params}, sort_keys=True,
                      ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(body.encode()).hexdigest()


def effect_key(identity_uuid: str, proposal_id: int) -> str:
    """Stable per proposal and unique across runtimes: the dedup anchor at the
    destination, so one proposal is at most one consequence (A7)."""
    return f"chip:{identity_uuid}:{proposal_id}"


def _unavailable(reason: str) -> Callable[..., str]:
    def fail(*_a: object) -> str:
        raise EffectUnavailable(reason, retry_after=60.0)
    return fail


class ChipsAdapter:
    """The one path from an approved proposal to the effect journal."""

    name = ADAPTER
    required_caps: frozenset[str] = frozenset()      # nothing is slotted by default

    def __init__(self, chips: ChipRegistry) -> None:
        self.chips = chips
        self.ctx: AdapterContext | None = None

    def init(self, ctx: AdapterContext) -> None:
        self.ctx = ctx

    def reconnect(self, ctx: AdapterContext) -> None:
        self.ctx = ctx

    def teardown(self) -> None:
        pass

    def on_event(self, event: dict) -> None:
        # Proposals are their own durable queue. Nothing reaches this adapter through
        # the inbox, so an event addressed to it is a mistake, never an approval.
        raise PermissionError("the chips adapter takes no events")

    def _effect(self, intent: dict, fresh: bool) -> Effect:
        key, name = intent["key"], intent["chip"]
        chip = self.chips.find(name)
        if chip is None:
            # This process does not carry the chip. Send nothing and block nothing: the
            # effect stays pending for a process that does.
            fail = _unavailable(f"chip {name} is not loaded")
            return Effect(key=key, intent=intent, required_cap=cap(name, intent["scope"]),
                          adapter=ADAPTER, do=fail, probe=fail)
        prepared = chip.prepare(key, intent["params"], fresh)
        return Effect(key=key, intent=intent, required_cap=cap(name, intent["scope"]),
                      adapter=ADAPTER, do=prepared.do, probe=prepared.probe)

    def build_effect(self, intent: dict) -> Effect:
        """Rebuild a journaled chip effect on recovery. Its intent already existed, so it
        is never fresh."""
        return self._effect(intent, fresh=False)

    def emit(self, proposal: sqlite3.Row) -> str:
        """Run one approved proposal through the journal. Returns the external id.

        A1: the row is read again here, and anything but an approved proposal on its way
        through the journal is refused before an intent exists.
        """
        assert self.ctx is not None
        row = self.ctx.conn.execute(
            "SELECT * FROM proposals WHERE id=? AND agent_id=?",
            (proposal["id"], self.ctx.agent_id)).fetchone()
        if (row is None or row["state"] not in DISPATCHABLE or row["decided_at"] is None
                or not row["effect_key"]):
            raise PermissionError(f"proposal {proposal['id']} is not approved")
        key = row["effect_key"]
        intent = {"adapter": ADAPTER, "key": key, "chip": row["chip"], "scope": row["scope"],
                  "params": json.loads(row["params"]), "proposal_id": row["id"]}
        fresh = self.ctx.conn.execute(
            "SELECT 1 FROM effects WHERE key=?", (key,)).fetchone() is None
        return self.ctx.emit_effect(self._effect(intent, fresh))
