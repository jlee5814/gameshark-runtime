"""Seeded fuzz of the presence state machine: the jack protocol under hostile ordering.

test_presence.py walks the scenarios a person thought of. This file walks the ones nobody
did: thousands of random steps mixing jacks from every surface, replays and reused ids,
right and wrong generations, drafts, disconnects, revocations, deadlines crossed by any
amount, runtime restarts, and owner takeovers whose old owner keeps trying to write.
After every step the whole durable state is checked against the protocol's invariants:

    P1  presence names exactly one surface, and at most one handoff is open
    P2  only the active surface at the current generation passes the surface guard, and
        a generation never belongs to two surfaces
    P3  a handoff moves only along preparing -> committed -> acked | reverted or
        preparing -> aborted, commits to exactly one generation, and never changes after
    D   a carried draft is offered only to the acked target while it holds presence, and
        its receipt is recorded at most once
    C   every change has a rightful cause: only the source at its generation or the
        prepare deadline commits a jack, only the target at its generation and before
        the ack deadline acks it, only a deadline, a lost target, or a revocation undoes
        it, and a correct request from the right surface is never refused
    A   a refused request changes nothing (one documented exception: an ack past its
        deadline commits the revert, then refuses)
    F   an owner that lost the lease changes nothing, whatever it tries
    L   once every deadline has passed, no handoff is left open

A failure names its seed and prints the steps that led to it, so it replays exactly:

    GAMESHARK_FUZZ_SEEDS=7 uv run pytest tests/test_presence_fuzz.py -k seed7
    GAMESHARK_FUZZ_SEEDS=0-499 GAMESHARK_FUZZ_STEPS=1000 uv run pytest tests/test_presence_fuzz.py

The clock is fake and nothing sleeps. The wire level twin, through the real gateway with
headless Mac and phone clients, is test_gateway_fuzz.py.
"""

from __future__ import annotations

import os
import random
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gameshark.clock import FakeClock
from gameshark.errors import FencedError, HandoffConflict, StalePresence
from gameshark.lease import LeaseManager
from gameshark.presence import (
    ABORTED,
    ACK_TIMEOUT_S,
    ACKED,
    COMMITTED,
    DELIVERED,
    PENDING,
    PREPARE_TIMEOUT_S,
    PREPARING,
    REVERTED,
    PresenceManager,
)
from gameshark.store import connect
from tests.helpers import AGENT

HOME = "mac"
SURFACES = ("mac", "phone", "tablet", "watch")
TTL = 30.0
REFUSALS = (StalePresence, HandoffConflict, LookupError, ValueError)
LEGAL = {
    PREPARING: {PREPARING, COMMITTED, ABORTED},
    COMMITTED: {COMMITTED, ACKED, REVERTED},
    ACKED: {ACKED},
    REVERTED: {REVERTED},
    ABORTED: {ABORTED},
}
FIXED = ("from_surface", "to_surface", "from_gen", "prepare_deadline", "created")


@dataclass
class Op:
    """One request: what was asked, by whom, and under which generation."""

    kind: str                         # jack | ready_out | ack_in | draft_ack | lost | evict | tick
    text: str
    run: Callable[[], object]
    hid: str | None = None
    surface: str | None = None
    gen: int | None = None
    polite: bool = False              # built to be correct: it may not be refused
    to: str | None = None             # a surface's jack: self or home
    target: str | None = None         # a jack: the surface it asks presence to move to


def _seeds() -> list[int]:
    spec = os.environ.get("GAMESHARK_FUZZ_SEEDS", "0-29")
    out: list[int] = []
    for part in spec.split(","):
        lo, _, hi = part.partition("-")
        out += range(int(lo), int(hi or lo) + 1)
    return out


STEPS = int(os.environ.get("GAMESHARK_FUZZ_STEPS", "250"))


class World:
    def __init__(self, db: Path, seed: int) -> None:
        self.db = db
        self.rng = random.Random(seed)
        self.clock = FakeClock()
        self.owner_n = 0
        self.zombies: list[PresenceManager] = []
        self.ids: list[str] = []
        self.trace: list[str] = []
        self.history: dict[int, str] = {}       # generation -> the surface that held it
        self.pm = self._boot()
        self.pm.ensure_home(HOME)
        self.gen = 0
        self.last: dict | None = None           # durable state after the previous step
        self.check(Op("boot", "boot", lambda: None), None, self.snapshot())

    # ------------------------------------------------------------------ plumbing
    @property
    def owner(self) -> str:
        return f"host-{self.owner_n}"

    def _boot(self) -> PresenceManager:
        conn = connect(self.db)
        lease = LeaseManager(conn, AGENT, self.clock)
        return PresenceManager(conn, AGENT, lease, lease.acquire(self.owner, TTL), self.clock)

    def snapshot(self) -> dict:
        conn = self.pm.conn
        presence = [dict(r) for r in conn.execute("SELECT * FROM presence WHERE agent_id=?",
                                                  (AGENT,))]
        handoffs = {r["id"]: dict(r) for r in conn.execute(
            "SELECT * FROM handoffs WHERE agent_id=? ORDER BY id", (AGENT,))}
        return {"presence": presence, "handoffs": handoffs}

    def new_id(self) -> str:
        self.ids.append(f"h{len(self.ids)}")
        return self.ids[-1]

    def some_id(self) -> str:
        """Usually a handoff that exists, recent ones more often; sometimes one that never did."""
        known = [r[0] for r in self.pm.conn.execute(
            "SELECT id FROM handoffs WHERE agent_id=? ORDER BY created DESC, id DESC LIMIT 6",
            (AGENT,))]
        if known and self.rng.random() < 0.95:
            return self.rng.choice(known)
        return "never-opened"

    def jack_id(self) -> str:
        return self.new_id() if not self.ids or self.rng.random() < 0.8 else self.some_id()

    def target_id(self) -> str:
        """Usually the open handoff, sometimes any id ever used."""
        h = self.pm.open_handoff()
        return h.id if h is not None and self.rng.random() < 0.8 else self.some_id()

    def near(self, right: int | None) -> int:
        right = self.pm.current().generation if right is None else right
        if self.rng.random() < 0.7:
            return right
        return max(0, right + self.rng.choice((-2, -1, 1, 2)))

    def who(self, right: str) -> str:
        return right if self.rng.random() < 0.7 else self.rng.choice(SURFACES)

    # ------------------------------------------------------------------ operations
    def op_jack_by(self, pm: PresenceManager) -> Op:
        s, hid = self.rng.choice(SURFACES), self.jack_id()
        gen = self.near(None)
        to = self.rng.choice(("self", "self", "home", "home", "sideways"))
        return Op("jack", f"jack_by({hid}, {s}@{gen}, {to})",
                  lambda: pm.request_jack_by(hid, s, gen, to), hid, s, gen, to=to,
                  target=s if to == "self" else HOME)

    def op_jack_operator(self, pm: PresenceManager) -> Op:
        hid, to = self.jack_id(), self.rng.choice(SURFACES)
        return Op("jack", f"jack_operator({hid}, {to})", lambda: pm.request_jack(hid, to), hid,
                  target=to)

    def op_ready_out(self, pm: PresenceManager) -> Op:
        hid = self.target_id()
        h = pm.handoff(hid)
        s = self.who(h.from_surface if h else HOME)
        gen = self.near(h.from_gen if h else None)
        draft = self.rng.choice((None, None, "", "half typed", "x" * 64))
        return Op("ready_out", f"ready_out({hid}, {s}@{gen}, {draft!r:.12})",
                  lambda: pm.ready_out(hid, s, gen, draft), hid, s, gen)

    def op_ack_in(self, pm: PresenceManager) -> Op:
        hid = self.target_id()
        h = pm.handoff(hid)
        s = self.who(h.to_surface if h else HOME)
        gen = self.near(h.to_gen if h else None)
        return Op("ack_in", f"ack_in({hid}, {s}@{gen})", lambda: pm.ack_in(hid, s, gen),
                  hid, s, gen)

    def op_draft_ack(self, pm: PresenceManager) -> Op:
        p = pm.current()
        offered = pm.pending_draft(p.surface, p.generation)
        hid = offered.id if offered is not None and self.rng.random() < 0.8 else self.some_id()
        h = pm.handoff(hid)
        s = self.who(h.to_surface if h else HOME)
        gen = self.near(h.to_gen if h else None)
        return Op("draft_ack", f"draft_ack({hid}, {s}@{gen})",
                  lambda: pm.draft_ack(hid, s, gen), hid, s, gen)

    def op_surface_lost(self, pm: PresenceManager) -> Op:
        s = self.rng.choice(SURFACES)
        return Op("lost", f"surface_lost({s})", lambda: pm.surface_lost(s), surface=s)

    def op_evict(self, pm: PresenceManager) -> Op:
        s = self.rng.choice(SURFACES)
        return Op("evict", f"evict({s})", lambda: pm.evict(s), surface=s)

    def op_tick(self, pm: PresenceManager) -> Op:
        return Op("tick", "tick()", pm.tick)

    def op_next(self, pm: PresenceManager) -> Op:
        """What a well behaved surface does next, so histories get deep: open a jack, let
        the source leave with a draft, let the target arrive and take the draft."""
        p, h = pm.current(), pm.open_handoff()
        s, g = p.surface, p.generation
        offered = pm.pending_draft(s, g)
        if h is None and offered is not None and self.rng.random() < 0.6:
            return Op("draft_ack", f"draft_ack({offered.id}, {s}@{g})",
                      lambda: pm.draft_ack(offered.id, s, g), offered.id, s, g, polite=True)
        if h is None:
            hid = self.new_id()
            if s != HOME and self.rng.random() < 0.5:
                return Op("jack", f"jack_by({hid}, {s}@{g}, home)",
                          lambda: pm.request_jack_by(hid, s, g, "home"), hid, s, g, True,
                          "home", HOME)
            t = self.rng.choice([x for x in SURFACES if x != s])
            return Op("jack", f"jack_by({hid}, {t}@{g}, self)",
                      lambda: pm.request_jack_by(hid, t, g, "self"), hid, t, g, True, "self", t)
        if h.state == PREPARING:
            draft = self.rng.choice((None, "half typed", "see you on the phone"))
            return Op("ready_out", f"ready_out({h.id}, {h.from_surface}@{h.from_gen}, "
                                   f"{draft!r:.12})",
                      lambda: pm.ready_out(h.id, h.from_surface, h.from_gen, draft),
                      h.id, h.from_surface, h.from_gen, True)
        return Op("ack_in", f"ack_in({h.id}, {h.to_surface}@{h.to_gen})",
                  lambda: pm.ack_in(h.id, h.to_surface, h.to_gen),
                  h.id, h.to_surface, h.to_gen, True)

    MUTATIONS = (op_next, op_next, op_next, op_next, op_next, op_jack_by, op_jack_operator,
                 op_ready_out, op_ready_out, op_ack_in, op_ack_in, op_draft_ack,
                 op_surface_lost, op_evict, op_tick)

    def advance(self) -> str:
        dt = self.rng.choice((0.1, 0.1, 0.5, 0.5, 1.0, 1.0, PREPARE_TIMEOUT_S - 0.1,
                              PREPARE_TIMEOUT_S, PREPARE_TIMEOUT_S + 0.1, 6.0,
                              ACK_TIMEOUT_S - 0.1, ACK_TIMEOUT_S, ACK_TIMEOUT_S + 0.1, 12.0))
        self.clock.advance(dt)
        self.pm.lease.renew(self.owner, self.pm.generation, TTL)     # the heartbeat
        return f"advance({dt})"

    def restart(self) -> str:
        """The runtime dies and the same host starts it again: a new connection, the same
        owner, the same lease generation, and nothing but the file to go on."""
        before = self.snapshot()
        self.pm.conn.close()
        self.pm = self._boot()
        assert self.snapshot() == before, "a restart changed durable presence state"
        return "restart()"

    def takeover(self) -> str:
        """The owner stalls past its lease and another host takes Stark. The old owner is
        kept as a zombie that will keep trying to write."""
        before = self.snapshot()
        self.clock.advance(TTL + 1.0)
        self.zombies.append(self.pm)
        self.owner_n += 1
        self.pm = self._boot()
        assert self.pm.generation == self.zombies[-1].generation + 1
        assert self.snapshot() == before, "a takeover changed durable presence state"
        return f"takeover(owner generation {self.pm.generation})"

    # ------------------------------------------------------------------ one step
    def step(self) -> None:
        r = self.rng.random()
        if r < 0.12:
            self.trace.append(self.advance())
            self.check(Op("advance", self.trace[-1], lambda: None), None, self.snapshot())
        elif r < 0.16:
            self.trace.append(self.restart())
        elif r < 0.18:
            self.trace.append(self.takeover())
        elif r < 0.26 and self.zombies:
            self.zombie_step()
        else:
            op = self.rng.choice(self.MUTATIONS)(self, self.pm)
            self.trace.append(op.text)
            try:
                op.run()
                err = None
            except REFUSALS as e:
                err = e
            self.trace[-1] += f" -> {type(err).__name__ if err else 'ok'}"
            self.check(op, err, self.snapshot())

    def zombie_step(self) -> None:
        z = self.rng.choice(self.zombies)
        op = self.rng.choice(self.MUTATIONS)(self, z)
        self.trace.append(f"zombie(gen {z.generation}).{op.text}")
        before = self.snapshot()
        try:
            op.run()
            outcome = "ok"
        except (FencedError, *REFUSALS) as e:
            outcome = type(e).__name__
        self.trace[-1] += f" -> {outcome}"
        # F: whatever it tried and however it ended, a fenced owner changed nothing.
        assert self.snapshot() == before, "an owner without the lease changed presence"

    # ------------------------------------------------------------------ invariants
    def check(self, op: Op, err: Exception | None, after: dict) -> None:
        pm = self.pm
        name, now = op.text, self.clock.now()
        before, self.last = self.last, after
        # P1
        assert len(after["presence"]) == 1, "presence must name exactly one surface"
        p = after["presence"][0]
        assert p["home"] == HOME and p["surface"] in SURFACES
        open_rows = [h for h in after["handoffs"].values()
                     if h["state"] in (PREPARING, COMMITTED)]
        assert len(open_rows) <= 1, "two handoffs are open at once"

        # P2: generations only grow, one step at a time, and never change hands.
        gen, surface = p["generation"], p["surface"]
        assert gen in (self.gen, self.gen + 1) or self.gen == 0, \
            f"generation jumped from {self.gen} to {gen}"
        assert self.history.setdefault(gen, surface) == surface, \
            f"generation {gen} belonged to {self.history[gen]} and now to {surface}"
        self.gen = gen
        for s in SURFACES:
            for g in (gen - 1, gen, gen + 1):
                active = (s, g) == (surface, gen)
                try:
                    pm.guard_surface_in_txn(s, g)
                    passed = True
                except StalePresence:
                    passed = False
                assert passed == active, f"surface guard for {s}@{g} is {passed}"
                # D: a draft is offered only to the acked target while it holds presence.
                offered = pm.pending_draft(s, g)
                if offered is not None:
                    assert active and offered.state == ACKED
                    assert (offered.to_surface, offered.to_gen) == (s, g)
                    assert offered.draft and offered.draft_state == PENDING

        # P3: each handoff only moves forward and commits to one generation.
        old = before["handoffs"] if before else {}
        for hid, h in after["handoffs"].items():
            prev = old.get(hid)
            if h["state"] in (COMMITTED, ACKED, REVERTED):
                assert h["to_gen"] == h["from_gen"] + 1, f"{hid} skipped a generation"
                assert self.history.get(h["to_gen"], h["to_surface"]) == h["to_surface"]
                assert h["ack_deadline"] is not None
            else:
                assert h["to_gen"] is None and h["draft"] is None
            assert (h["draft_state"] is None) == (h["draft"] is None)
            if prev is None:
                assert h["state"] == PREPARING, f"{hid} was born {h['state']}"
                assert op.kind == "jack" and op.hid == hid and err is None, \
                    f"{hid} was opened by {name}"
                was = before["presence"][0] if before else p
                assert (h["from_surface"], h["from_gen"]) == (was["surface"], was["generation"])
                assert h["to_surface"] != h["from_surface"], f"{hid} jacks a surface to itself"
                if op.to == "self":      # any surface may pull Stark, from a current view
                    assert (h["to_surface"], op.gen) == (op.surface, was["generation"]), \
                        f"{name} pulled presence from a stale view"
                elif op.to == "home":    # only the holder may send him home
                    assert (op.surface, op.gen) == (was["surface"], was["generation"]), \
                        f"{name} sent Stark home without holding him"
                    assert h["to_surface"] == HOME
                continue
            self.cause(op, err, hid, prev, h, now, before["presence"][0], p)
            assert h["state"] in LEGAL[prev["state"]], \
                f"{hid} moved {prev['state']} -> {h['state']}"
            assert all(h[k] == prev[k] for k in FIXED), f"{hid} was rewritten"
            if prev["to_gen"] is not None:
                assert (h["to_gen"], h["draft"]) == (prev["to_gen"], prev["draft"])
            if h["draft_state"] != prev["draft_state"] and prev["draft_state"] is not None:
                assert (prev["draft_state"], h["draft_state"]) == (PENDING, DELIVERED)
                assert h["state"] == ACKED, f"{hid} delivered its draft while {h['state']}"
        committed = [h["to_gen"] for h in after["handoffs"].values() if h["to_gen"]]
        assert len(committed) == len(set(committed)), "two handoffs share a generation"

        # The open handoff and presence agree.
        if open_rows:
            h = open_rows[0]
            holder = ((h["from_surface"], h["from_gen"]) if h["state"] == PREPARING
                      else (h["to_surface"], h["to_gen"]))
            assert (surface, gen) == holder, f"presence disagrees with open {h['id']}"

        # C: a jack that was answered is the jack that was asked for, new or replayed.
        if op.kind == "jack" and err is None:
            assert after["handoffs"][op.hid]["to_surface"] == op.target, \
                f"{name} was answered with a jack to {after['handoffs'][op.hid]['to_surface']}"

        # C: presence moves only with a commit, a revert, or the holder's revocation.
        if before is not None and before["presence"][0] != p:
            was = before["presence"][0]
            moved = [h for k, h in after["handoffs"].items()
                     if k in old and h["state"] != old[k]["state"]
                     and h["state"] in (COMMITTED, REVERTED)]
            evicted = op.kind == "evict" and op.surface == was["surface"]
            assert moved or evicted, f"{name} moved presence with no handoff behind it"

        # C: a correct request from the right surface is honored. Only time can refuse it.
        if op.polite and err is not None:
            h = old.get(op.hid or "")
            late = (op.kind == "ack_in" and h is not None and now >= h["ack_deadline"])
            assert late, f"the correct request {name} was refused: {err}"

        # A: a refusal changes nothing, except a late ack, which reverts and then refuses.
        if err is not None and before is not None and after != before:
            changed = [k for k in after["handoffs"]
                       if after["handoffs"][k] != before["handoffs"].get(k)]
            late_ack = (name.startswith("ack_in") and isinstance(err, StalePresence)
                        and len(changed) == 1
                        and before["handoffs"][changed[0]]["state"] == COMMITTED
                        and after["handoffs"][changed[0]]["state"] == REVERTED)
            assert late_ack, f"{name} raised {type(err).__name__} and still changed state"

    @staticmethod
    def cause(op: Op, err: Exception | None, hid: str, prev: dict, h: dict, now: float,
              was: dict, p: dict) -> None:
        """C: the request that changed this handoff was entitled to. was and p are the
        presence row before and after it."""
        by = (op.surface, op.gen)
        involved = op.surface in (h["from_surface"], h["to_surface"])
        move = (prev["state"], h["state"])
        why = f"{op.text} moved {hid} {move[0]} -> {move[1]}"
        if move == (PREPARING, COMMITTED):
            source = (op.kind == "ready_out" and op.hid == hid and err is None
                      and by == (h["from_surface"], h["from_gen"]))
            deadline = op.kind == "tick" and now >= h["prepare_deadline"]
            assert source or deadline, why
            if deadline:
                assert h["draft"] is None, f"{hid} carried a draft past a silent source"
        elif move == (COMMITTED, ACKED):
            assert (op.kind == "ack_in" and op.hid == hid and err is None
                    and by == (h["to_surface"], h["to_gen"])
                    and now < h["ack_deadline"]), why
        elif move == (COMMITTED, REVERTED):
            deadline = op.kind == "tick" and now >= h["ack_deadline"]
            late_ack = (op.kind == "ack_in" and op.hid == hid and now >= h["ack_deadline"]
                        and by == (h["to_surface"], h["to_gen"]) and err is not None)
            lost = op.kind == "lost" and op.surface == h["to_surface"]
            revoked = op.kind == "evict" and involved
            assert deadline or late_ack or lost or revoked, why
            # Never back to the target that failed, and never to a revoked surface: home,
            # or the source when home itself was the target.
            back = HOME if revoked or h["to_surface"] != HOME else h["from_surface"]
            assert (p["surface"], p["generation"]) == (back, h["to_gen"] + 1), \
                f"{hid} reverted to {p['surface']}@{p['generation']}, not {back}"
        elif move == (PREPARING, ABORTED):
            lost = op.kind == "lost" and op.surface == h["to_surface"]
            assert lost or (op.kind == "evict" and involved), why
        if prev["draft_state"] == PENDING and h["draft_state"] == DELIVERED:
            assert (op.kind == "draft_ack" and op.hid == hid and err is None
                    and by == (h["to_surface"], h["to_gen"])
                    and by == (was["surface"], was["generation"])), \
                f"{op.text} confirmed a draft that was not its to confirm"

    def settle(self) -> None:
        """L: with every deadline behind us, ticking leaves nothing open."""
        for _ in range(4):
            self.clock.advance(max(PREPARE_TIMEOUT_S, ACK_TIMEOUT_S) + 1.0)
            self.pm.lease.renew(self.owner, self.pm.generation, TTL)
            self.pm.tick()
            self.trace.append("settle tick()")
            self.check(Op("tick", "tick()", lambda: None), None, self.snapshot())
        assert self.pm.open_handoff() is None, "a handoff outlived every deadline"


@pytest.mark.parametrize("seed", _seeds(), ids=lambda s: f"seed{s}")
def test_random_handoff_histories_keep_every_invariant(tmp_path, seed):
    world = World(tmp_path / "runtime.db", seed)
    step = 0
    try:
        for step in range(STEPS):
            world.step()
        world.settle()
    except Exception as e:
        tail = "\n  ".join(world.trace[-25:])
        raise AssertionError(
            f"seed {seed}, step {step}: {type(e).__name__}: {e}\n"
            f"replay: GAMESHARK_FUZZ_SEEDS={seed} GAMESHARK_FUZZ_STEPS={STEPS} "
            f"pytest tests/test_presence_fuzz.py\nlast steps:\n  {tail}") from e


def test_the_fuzzer_reaches_every_state_and_every_refusal(tmp_path):
    """The fuzz is only evidence if it gets somewhere. One fixed run must commit, ack,
    revert, and abort jacks, deliver drafts, survive restarts and takeovers, and hit each
    kind of refusal, or its weights have drifted into testing nothing."""
    world = World(tmp_path / "runtime.db", seed=1)
    for _ in range(3000):
        world.step()
    world.settle()
    states = {h["state"] for h in world.snapshot()["handoffs"].values()}
    assert states == {ACKED, REVERTED, ABORTED}                 # nothing open, all kinds
    assert any(h["draft_state"] == DELIVERED for h in world.snapshot()["handoffs"].values())
    seen = " ".join(world.trace)
    for marker in ("StalePresence", "HandoffConflict", "LookupError", "ValueError",
                   "FencedError", "restart()", "takeover(", "zombie("):
        assert marker in seen, f"3000 steps never produced {marker}"
    assert world.pm.current().generation > 50 and len(world.history) > 50


# ---------------------------------------------------------------------- the fuzz has teeth
def _no_lease_guard(mp) -> None:
    mp.setattr(LeaseManager, "guard_in_txn", lambda self, generation: None)


def _revert_keeps_the_generation(mp) -> None:
    real = PresenceManager._revert_in_txn

    def revert(self, conn, row, now, back=None):
        real(self, conn, row, now, back)
        conn.execute("UPDATE presence SET generation=generation-1 WHERE agent_id=?",
                     (self.agent_id,))
    mp.setattr(PresenceManager, "_revert_in_txn", revert)


def _deadlines_fire_early(mp) -> None:
    real = PresenceManager.tick

    def tick(self):
        self.clock.advance(2.0)
        try:
            return real(self)
        finally:
            self.clock.advance(-2.0)
    mp.setattr(PresenceManager, "tick", tick)


def _any_lost_surface_resolves_the_jack(mp) -> None:
    real = PresenceManager.surface_lost

    def surface_lost(self, surface):
        h = self.open_handoff()
        return real(self, h.to_surface if h is not None else surface)
    mp.setattr(PresenceManager, "surface_lost", surface_lost)


def _a_surface_keeps_writing_after_it_lost_presence(mp) -> None:
    mp.setattr(PresenceManager, "guard_surface_in_txn", lambda self, surface, gen: None)


BUGS = {
    "an owner without the lease still writes": _no_lease_guard,
    "a revert keeps the generation": _revert_keeps_the_generation,
    "deadlines fire two seconds early": _deadlines_fire_early,
    "any lost surface resolves the jack": _any_lost_surface_resolves_the_jack,
    "the surface guard admits everyone": _a_surface_keeps_writing_after_it_lost_presence,
}


@pytest.mark.parametrize("bug", sorted(BUGS))
def test_the_fuzz_finds_a_seeded_protocol_bug(tmp_path, monkeypatch, bug):
    """Passing on correct code proves little unless the same run fails on wrong code. Each
    case breaks one rule of the real PresenceManager, without copying any of it, and the
    default budget must notice within ten seeds."""
    BUGS[bug](monkeypatch)
    for seed in range(10):
        try:
            world = World(tmp_path / f"runtime-{seed}.db", seed)
            for _ in range(STEPS):
                world.step()
            world.settle()
        except AssertionError:
            return                                    # found
    pytest.fail(f"ten seeds of {STEPS} steps never noticed: {bug}")
