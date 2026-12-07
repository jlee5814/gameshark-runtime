"""Attention: which updates may interrupt, decided once, claimed once, by the holder only.

N1 an update interrupts at most once; N2 only the surface holding presence claims, never
while a jack is open; N3 quiet wins; N4 nothing leaves the feed until acknowledged; N5 a
stale update never interrupts. Coordinator side on a fake clock; the wire path is in
test_attention_gateway.py. A restart is a fresh connection on the same file.
"""

from __future__ import annotations

import random
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from companion import Companion
from gameshark import attention as att
from gameshark.attention import AttentionStore
from gameshark.classify import KINDS
from gameshark.errors import CrashInjected, FencedError, StalePresence
from gameshark.lease import LeaseManager
from gameshark.presence import PresenceManager
from gameshark.store import connect, write_txn
from tests.helpers import AGENT, HOST


class Env:
    def __init__(self, db: Path, clock, owner: str = HOST, crash=None) -> None:
        self.conn = connect(db)
        self.clock = clock
        self.lease = LeaseManager(self.conn, AGENT, clock)
        self.gen = self.lease.acquire(owner, 30.0)
        self.pm = PresenceManager(self.conn, AGENT, self.lease, self.gen, clock)
        self.pm.ensure_home("mac")
        self.at = AttentionStore(self.conn, AGENT, self.lease, self.gen, self.pm, clock,
                                 crash=crash)
        self.banners: list[dict] = []
        self.comp = Companion(self.conn, on_new=self.banners.append, fenced=self._fenced,
                              agent_id=AGENT, now=clock.now)
        self.n = 0

    def _fenced(self, fn):
        with write_txn(self.conn):
            self.lease.guard_in_txn(self.gen)
            return fn(self.conn)

    def note(self, kind: str, key: str | None = None) -> int:
        """Deliver one update of kind to the feed; return its feed id."""
        self.n += 1
        op = key or f"notify:o/r:1:{kind}:{self.n}"
        self.comp.write(op, "o/r", 1, kind, f"ev{self.n}", f"{kind} happened", "because")
        return self.conn.execute("SELECT rowid FROM notifications WHERE op_key=?",
                                 (op,)).fetchone()[0]

    def item(self, nid: int) -> dict:
        return next(i for i in self.at.items(include_read=True, limit=1000) if i["id"] == nid)

    def holder(self) -> tuple[str, int]:
        p = self.pm.current()
        return p.surface, p.generation

    def claim(self, ids: list[int], op: str | None = None) -> list[int]:
        self.n += 1
        return self.at.announce(*self.holder(), op or f"op{self.n}", ids)[0]

    def jack_to(self, surface: str, hid: str) -> int:
        """A complete jack from the holder to surface; return its generation."""
        s, g = self.holder()
        self.pm.request_jack(hid, surface)
        to_gen = self.pm.ready_out(hid, s, g).to_gen
        self.pm.ack_in(hid, surface, to_gen)
        return to_gen

    def beat(self, seconds: float) -> None:
        """Pass time on a live owner, renewing the lease as the heartbeat does."""
        while seconds > 0:
            step = min(10.0, seconds)
            self.clock.advance(step)
            seconds -= step
            self.lease.renew(HOST, self.gen, 30.0)


@pytest.fixture
def env(paths, clock) -> Env:
    return Env(paths["runtime"], clock)


# ---------------------------------------------------------------------- priority and mode
def test_priority_is_a_fixed_function_of_the_kind():
    urgent = {k for k in KINDS if att.priority_of(k) == att.URGENT}
    assert urgent == {"ci_failure", "change_request", "system"}
    assert att.priority_of("a kind from the future") == att.NORMAL


def test_by_default_only_urgent_updates_may_interrupt(env):
    fail, review = env.note("ci_failure"), env.note("new_review")
    assert env.at.current().view() == {"mode": "urgent", "effective": "urgent",
                                       "quiet_until": None}
    assert (env.item(fail)["priority"], env.item(fail)["interrupt"]) == ("urgent", True)
    assert (env.item(review)["priority"], env.item(review)["interrupt"]) == ("normal", False)
    assert env.at.counts() == {"unread": 2, "urgent": 1}        # N4: both are in the feed


@pytest.mark.parametrize("mode, expected", [
    ("all", (True, True)), ("urgent", (True, False)), ("quiet", (False, False))])
def test_the_standing_mode_decides_what_may_interrupt(env, mode, expected):
    env.at.set("mac", "o1", mode=mode)
    fail, review = env.note("ci_failure"), env.note("new_review")
    assert (env.item(fail)["interrupt"], env.item(review)["interrupt"]) == expected
    # The banner hook hears the decision; under quiet it is told to stay silent.
    assert [b["quiet"] for b in env.banners] == [mode == "quiet"] * 2
    assert [b["attention"] for b in env.banners] == [
        "interrupt" if e else "wait" for e in expected]


def test_a_timed_quiet_lies_over_the_standing_mode_and_ends_on_schedule(env):
    env.at.set("mac", "o1", mode="all")
    at = env.at.set("phone", "o2", quiet_for_s=3600)
    assert (at.mode, at.effective, at.quiet_until) == ("all", "quiet", env.clock.now() + 3600)
    during = env.note("ci_failure")
    env.beat(3599)
    assert env.at.current().effective == "quiet"
    env.beat(1)
    at = env.at.current()
    assert (at.mode, at.effective, at.quiet_until) == ("all", "all", None)
    after = env.note("new_review")
    assert (env.item(during)["interrupt"], env.item(after)["interrupt"]) == (False, True)


def test_a_resent_timed_quiet_never_extends_its_deadline(env):
    first = env.at.set("mac", "o1", quiet_for_s=600)
    env.beat(500)
    again = env.at.set("mac", "o1", quiet_for_s=600)
    assert again.replayed and again.quiet_until == first.quiet_until
    env.beat(100)
    assert env.at.current().effective == "urgent"


def test_setting_a_mode_ends_a_timed_quiet(env):
    env.at.set("mac", "o1", quiet_for_s=600)
    at = env.at.set("mac", "o2", mode="urgent")
    assert (at.effective, at.quiet_until) == ("urgent", None)


@pytest.mark.parametrize("kw", [
    {}, {"mode": "all", "quiet_for_s": 60}, {"mode": "loud"}, {"quiet_for_s": 0},
    {"quiet_for_s": -5}, {"quiet_for_s": True}, {"quiet_for_s": "60"},
    {"quiet_for_s": att.MAX_QUIET_S + 1}, {"quiet_for_s": float("nan")}])
def test_bad_settings_are_refused_and_change_nothing(env, kw):
    with pytest.raises(ValueError):
        env.at.set("mac", "o1", **kw)
    assert env.at.current().view()["mode"] == "urgent"
    assert env.conn.execute("SELECT COUNT(*) FROM attention_ops").fetchone()[0] == 0


def test_a_reused_op_with_another_setting_is_refused(env):
    env.at.set("mac", "o1", mode="quiet")
    with pytest.raises(ValueError, match="already used"):
        env.at.set("mac", "o1", mode="all")
    assert env.at.current().mode == "quiet"
    assert env.at.set("mac", "o1", mode="quiet").replayed


def test_a_redelivered_update_keeps_its_first_decision(env):
    """Recovery may run a delivery twice. The second write is a no op: the row keeps the
    decision made under the mode in force the first time, and no second banner fires."""
    nid = env.note("ci_failure", key="notify:o/r:1:ci_failure:same")
    env.at.set("mac", "o1", mode="quiet")
    assert env.note("ci_failure", key="notify:o/r:1:ci_failure:same") == nid
    row = env.conn.execute("SELECT attention FROM notifications WHERE rowid=?",
                           (nid,)).fetchone()
    assert row["attention"] == "interrupt" and len(env.banners) == 1


# ---------------------------------------------------------------------- claiming (N1, N2)
def test_the_holder_claims_once_and_nobody_claims_again(env):
    nid = env.note("ci_failure")
    assert env.claim([nid]) == [nid]
    item = env.item(nid)
    assert (item["announced"], item["interrupt"], item["read"]) == (True, False, False)
    assert env.claim([nid]) == []                               # N1, a later attempt
    row = env.conn.execute("SELECT announced_surface, announced_gen FROM notifications "
                           "WHERE rowid=?", (nid,)).fetchone()
    assert tuple(row) == ("mac", 1)


def test_a_resent_claim_gets_its_first_answer_and_claims_nothing_new(env):
    a, b = env.note("ci_failure"), env.note("change_request")
    assert env.at.announce("mac", 1, "op-x", [a]) == ([a], False)
    assert env.at.announce("mac", 1, "op-x", [a, b]) == ([a], True)   # the lost reply case
    assert env.item(b)["interrupt"] is True                     # b is still on offer


@pytest.mark.parametrize("surface, gen", [("phone", 1), ("mac", 0), ("mac", 2), ("ghost", 1)])
def test_only_the_holder_at_its_generation_may_claim_or_acknowledge(env, surface, gen):
    nid = env.note("ci_failure")
    with pytest.raises(StalePresence):
        env.at.announce(surface, gen, "op1", [nid])
    with pytest.raises(StalePresence):
        env.at.ack(surface, gen, [nid])
    with pytest.raises(StalePresence):
        env.at.ack(surface, gen)
    item = env.item(nid)
    assert (item["announced"], item["read"], item["interrupt"]) == (False, False, True)


def test_nothing_is_claimed_while_a_jack_is_open(env):
    nid = env.note("ci_failure")
    env.pm.request_jack("h1", "phone")
    assert env.claim([nid]) == []                               # preparing: mac still holds
    to_gen = env.pm.ready_out("h1", "mac", 1).to_gen
    assert env.at.announce("phone", to_gen, "op-p", [nid]) == ([], False)   # committed
    env.pm.ack_in("h1", "phone", to_gen)
    assert env.at.announce("phone", to_gen, "op-p2", [nid]) == ([nid], False)
    with pytest.raises(StalePresence):                          # the Mac is a ghost now
        env.at.announce("mac", 1, "op-m", [nid])


def test_a_surface_that_arrives_later_is_not_offered_what_was_already_spoken(env):
    spoken, fresh = env.note("ci_failure"), None
    assert env.claim([spoken]) == [spoken]
    gen = env.jack_to("phone", "h1")
    fresh = env.note("change_request")
    assert [i["id"] for i in env.at.items() if i["interrupt"]] == [fresh]
    assert env.at.announce("phone", gen, "op1", [spoken, fresh]) == ([fresh], False)


# ---------------------------------------------------------------------- quiet and staleness
def test_quiet_set_after_an_update_arrived_still_stops_the_claim(env):
    nid = env.note("ci_failure")                                # offered under urgent
    env.at.set("phone", "o1", quiet_for_s=60)
    assert env.claim([nid]) == []                               # N3
    assert env.item(nid)["interrupt"] is True                   # the offer itself stands
    env.beat(61)
    assert env.claim([nid]) == [nid]                            # quiet over, still fresh


def test_an_offer_lapses_and_the_update_stays_unread(env):
    nid = env.note("ci_failure")
    env.beat(att.INTERRUPT_TTL_S - 1)
    assert env.item(nid)["interrupt"] is True
    env.beat(1)
    assert env.item(nid)["interrupt"] is False                  # N5
    assert env.claim([nid]) == []
    assert env.at.counts() == {"unread": 1, "urgent": 1}        # N4


def test_an_update_that_was_read_is_never_announced(env):
    nid = env.note("ci_failure")
    assert env.at.ack("mac", 1, [nid]) == 1
    assert env.item(nid)["interrupt"] is False and env.claim([nid]) == []


# ---------------------------------------------------------------------- acknowledging
def test_ack_marks_read_once_and_ack_all_clears_the_rest(env):
    a, b, c = env.note("ci_failure"), env.note("comment"), env.note("new_review")
    assert env.at.ack("mac", 1, [a, a, 999]) == 1               # unknown ids are no ops
    assert env.at.ack("mac", 1, [a]) == 0                       # repeating changes nothing
    assert env.at.counts() == {"unread": 2, "urgent": 0}
    assert [i["id"] for i in env.at.items()] == [b, c]
    assert env.at.ack("mac", 1) == 2
    assert env.at.counts() == {"unread": 0, "urgent": 0} and env.at.items() == []
    assert [i["read"] for i in env.at.items(include_read=True)] == [True, True, True]


@pytest.mark.parametrize("ids", [[], [0], [-1], [True], ["1"], [1.0], list(range(1, 102))])
def test_malformed_id_lists_are_refused(env, ids):
    with pytest.raises(ValueError):
        env.at.ack("mac", 1, ids)
    with pytest.raises(ValueError):
        env.at.announce("mac", 1, "op1", ids)


def test_the_view_holds_the_newest_fifty_and_counts_them_all(env):
    ids = [env.note("comment") for _ in range(60)]
    env.clock.advance(1)
    view = env.at.view()
    assert (view["unread"], len(view["items"])) == (60, att.FEED_LIMIT)
    assert {i["id"] for i in view["items"]} <= set(ids)


# ---------------------------------------------------------------------- durability and fencing
def test_mode_deadline_and_claims_survive_a_restart(paths, clock, env):
    env.at.set("mac", "o1", mode="all")
    spoken, waiting = env.note("comment"), env.note("comment")
    assert env.claim([spoken], op="op-s") == [spoken]
    env.beat(20)
    until = env.at.set("mac", "o4", quiet_for_s=600).quiet_until
    env.conn.close()

    again = Env(paths["runtime"], clock)
    at = again.at.current()
    assert (at.mode, at.effective, at.quiet_until) == ("all", "quiet", until)
    assert again.item(spoken)["announced"] and again.item(waiting)["interrupt"]
    assert again.at.announce("mac", 1, "op-s", [spoken]) == ([spoken], True)
    assert again.at.set("mac", "o4", quiet_for_s=600).replayed


def test_a_claim_that_committed_before_a_crash_is_never_made_twice(paths, clock):
    def crash(label: str) -> None:
        if label == "N1_after_announce":
            raise CrashInjected(label)

    env = Env(paths["runtime"], clock, crash=crash)
    nid = env.note("ci_failure")
    with pytest.raises(CrashInjected):                          # durable; answer never heard
        env.at.announce("mac", 1, "op-1", [nid])
    env.conn.close()

    again = Env(paths["runtime"], clock)
    assert again.at.announce("mac", 1, "op-1", [nid]) == ([nid], True)    # the same answer
    assert again.at.announce("mac", 1, "op-2", [nid]) == ([], False)      # and never another


def test_an_owner_that_lost_the_lease_changes_nothing(paths, clock, env):
    nid = env.note("ci_failure")
    clock.advance(31)
    Env(paths["runtime"], clock, owner="host-2")                # takeover
    for attempt in (lambda: env.at.set("mac", "o1", mode="quiet"),
                    lambda: env.at.ack("mac", 1, [nid]),
                    lambda: env.at.announce("mac", 1, "op1", [nid])):
        with pytest.raises(FencedError):
            attempt()
    row = env.conn.execute("SELECT read_at, announced_at FROM notifications").fetchone()
    assert tuple(row) == (None, None)
    assert env.conn.execute("SELECT COUNT(*) FROM attention").fetchone()[0] == 0


def test_updates_from_before_this_phase_wait_and_still_count_by_kind(paths, clock, env):
    Companion(env.conn).write("notify:o/r:1:ci_failure:old", "o/r", 1, "ci_failure", "e0",
                              "old failure", "because")         # no identity: no decision
    row = env.conn.execute("SELECT priority, attention, announce_by FROM notifications"
                           ).fetchone()
    assert tuple(row) == (None, None, None)
    [item] = env.at.items()
    assert (item["priority"], item["interrupt"]) == ("urgent", False)
    assert env.at.counts() == {"unread": 1, "urgent": 1}
    assert env.claim([item["id"]]) == []


def test_a_database_from_before_this_phase_migrates_in_place(tmp_path, clock):
    db = tmp_path / "old.db"
    raw = sqlite3.connect(db)
    raw.executescript(
        "CREATE TABLE notifications (op_key TEXT PRIMARY KEY, repo TEXT NOT NULL, "
        "pr INTEGER NOT NULL, kind TEXT NOT NULL, event_id TEXT NOT NULL, "
        "summary TEXT NOT NULL, reason TEXT NOT NULL, created REAL NOT NULL, url TEXT, "
        "read_at REAL);"
        "INSERT INTO notifications VALUES('k1','o/r',1,'ci_failure','e1','s','r',1.0,NULL,NULL);")
    raw.close()
    env = Env(db, clock)
    [item] = env.at.items()
    assert (item["kind"], item["interrupt"], item["read"]) == ("ci_failure", False, False)
    assert env.item(env.note("ci_failure"))["interrupt"] is True


# ---------------------------------------------------------------------- randomized
@pytest.mark.parametrize("seed", range(40), ids=lambda s: f"seed{s}")
def test_random_histories_interrupt_at_most_once_and_only_through_the_holder(paths, clock,
                                                                            seed):
    """Random updates, modes, jacks, claims from every surface, acknowledgements, and time.
    After every step: a claim, once recorded, never changes (N1); it names the surface
    that held presence at that generation, with no jack open (N2); it was never granted
    under quiet (N3), after its offer lapsed (N5), or for a read update; and no update
    ever leaves the feed except by an acknowledgement from the holder (N4)."""
    rng = random.Random(seed)
    env = Env(paths["runtime"], clock)
    surfaces = ("mac", "phone", "pad")
    claims: dict[int, tuple] = {}
    born: dict[int, float] = {}
    acked: set[int] = set()
    hid = 0

    for step in range(200):
        r = rng.random()
        holder, gen = env.holder()
        ids = sorted(born)
        if r < 0.25:
            nid = env.note(rng.choice(("ci_failure", "change_request", "comment",
                                       "new_review")))
            born[nid] = clock.now()
        elif r < 0.35:
            env.n += 1
            if rng.random() < 0.6:
                env.at.set(rng.choice(surfaces), f"s{env.n}", mode=rng.choice(att.MODES))
            else:
                env.at.set(rng.choice(surfaces), f"s{env.n}",
                           quiet_for_s=rng.choice((30, 300, 2000)))
        elif r < 0.45:
            h = env.pm.open_handoff()
            try:
                if h is None:                                   # open one, maybe finish it
                    hid += 1
                    target = rng.choice([s for s in surfaces if s != holder])
                    env.pm.request_jack(f"h{hid}", target)
                    if rng.random() < 0.8:
                        to_gen = env.pm.ready_out(f"h{hid}", holder, gen).to_gen
                        if rng.random() < 0.8:
                            env.pm.ack_in(f"h{hid}", target, to_gen)
                elif h.state == "preparing":
                    env.pm.ready_out(h.id, h.from_surface, h.from_gen)
                else:
                    env.pm.ack_in(h.id, h.to_surface, h.to_gen)
            except StalePresence:
                pass                                            # an ack past its deadline
        elif r < 0.55:
            env.beat(rng.choice((5, 60, 400, 1000)))
            env.pm.tick()
        elif r < 0.65 and ids:
            who = holder if rng.random() < 0.7 else rng.choice(surfaces)
            pick = rng.sample(ids, min(len(ids), rng.randint(1, 3)))
            try:
                env.at.ack(who, gen, pick)
                acked.update(pick)
            except StalePresence:
                pass
        elif ids:
            who = holder if rng.random() < 0.7 else rng.choice(surfaces)
            g = gen if rng.random() < 0.8 else gen + rng.choice((-1, 1))
            pick = rng.sample(ids, min(len(ids), rng.randint(1, 4)))
            quiet = env.at.current().effective == "quiet"
            jack_open = env.pm.open_handoff() is not None
            before = {i["id"]: i for i in env.at.items(include_read=True, limit=1000)}
            env.n += 1
            try:
                got, replayed = env.at.announce(who, g, f"c{env.n}", pick)
            except StalePresence:
                assert (who, g) != (holder, gen), f"step {step}: the holder was refused"
                got = []
            else:
                assert (who, g) == (holder, gen) and not replayed
                assert not (got and (quiet or jack_open)), f"step {step}: claimed under quiet"
                assert got == [i for i in sorted(pick) if before[i]["interrupt"]] or (
                    (quiet or jack_open) and got == []), f"step {step}: wrong claim set"
            for nid in got:
                assert nid not in claims, f"step {step}: {nid} interrupted twice"
                assert clock.now() - born[nid] < att.INTERRUPT_TTL_S and nid not in acked
                claims[nid] = (who, g)

        rows = env.conn.execute("SELECT rowid, read_at, announced_surface, announced_gen "
                                "FROM notifications").fetchall()
        assert {x[0] for x in rows} == set(born), "an update left the feed"
        assert {x[0] for x in rows if x[1] is not None} == acked
        assert {x[0]: (x[2], x[3]) for x in rows if x[2] is not None} == claims
