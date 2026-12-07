"""Seeded fuzz of the surface protocol on the wire: headless Mac, pad, and phone clients
against the real gateway, the real coordinator loop, and the real clock.

test_presence_fuzz.py checks the handoff state machine in isolation, with a fake clock.
This file drives the same protocol the way StarkMac and Stark Pocket do: frames over the
authenticated Unix socket and over pinned TLS with a paired device key, through
SurfaceAPI, with replies coming from the inference executor while jacks are in flight.
The clients are gameshark.gateway_client, which speaks the frames StarkKit speaks.

Each step is one thing a surface or its user can do, right or wrong: send (new, resent,
resent with other text, under a stale generation), jack in or home, leave, arrive,
confirm a draft, drop the connection, relaunch the app, hold replies, wait out a
deadline, or relaunch the runtime itself. After every step the database is read from
outside and checked:

    W1  one presence row, at most one open handoff, generations only grow, and a
        generation never belongs to two surfaces, across runtime relaunches too
    W2  every accepted user message exists exactly once, at the seq it was answered
        with, under a generation that belonged to the surface that sent it; every
        refused one left nothing
    W3  a resend returns the first answer; a resend with other text is refused
    W4  a request is refused only with stale_presence, handoff_conflict, or invalid,
        and a correct request is not refused unless presence moved under it
    W5  the conversation has no gap, no duplicate, and never two replies in a row
    W6  Stark's identity never changes
    W7  once the deadlines pass with every surface connected, no handoff is open and
        the newest message has its reply

Nothing here depends on timing: a deadline may fire between any two steps, and every
check holds either way. Process death is not in scope here (tests/test_gateway_daemon.py
kills the real daemon); the runtime relaunch here is a clean stop and a fresh start on
the same database.

    GAMESHARK_WIRE_FUZZ_SEEDS=0-49 GAMESHARK_WIRE_FUZZ_STEPS=200 \\
        uv run pytest tests/test_gateway_fuzz.py
"""

from __future__ import annotations

import itertools
import os
import random
import sqlite3
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gameshark import devices as dv
from gameshark.gateway_client import GatewayError, pair_device
from gameshark.presence import ABORTED, ACKED, COMMITTED, PREPARING, REVERTED
from gameshark.stark_chat import CONVERSATION
from gameshark.store import connect
from tests.gateway_runtime import Runtime, short_dir
from tests.helpers import AGENT

REFUSALS = {"stale_presence", "handoff_conflict", "invalid"}
# Between two reads the real clock may carry a handoff through more than one transition,
# so the legal moves are the closure of the state machine, never a step backwards.
LEGAL = {
    PREPARING: {PREPARING, COMMITTED, ABORTED, ACKED, REVERTED},
    COMMITTED: {COMMITTED, ACKED, REVERTED},
    ACKED: {ACKED},
    REVERTED: {REVERTED},
    ABORTED: {ABORTED},
}
PREPARE_S, ACK_S = 2.0, 1.0            # the deadlines tests/gateway_runtime.py serves with


def _seeds() -> list[int]:
    spec = os.environ.get("GAMESHARK_WIRE_FUZZ_SEEDS", "0-3")
    out: list[int] = []
    for part in spec.split(","):
        lo, _, hi = part.partition("-")
        out += range(int(lo), int(hi or lo) + 1)
    return out


STEPS = int(os.environ.get("GAMESHARK_WIRE_FUZZ_STEPS", "60"))


class Wire:
    def __init__(self, db: Path, seed: int) -> None:
        self.db = db
        self.rng = random.Random(seed)
        self.sock_dir = short_dir()
        self.rt = Runtime(db, self.sock_dir, lan=True).start()
        conn = connect(db)
        try:
            pid, secret = dv.create_pairing(conn, AGENT, "Fuzz Phone", time.time(), 300.0)
        finally:
            conn.close()
        self.device_id, phone, self.key = pair_device(
            "127.0.0.1", self.rt.port, self.rt.identity.pin, pid, secret, "Fuzz Phone")
        self.surfaces = ("mac", "pad", phone)
        self.clients: dict[str, object] = {}
        self.reader = sqlite3.connect(db, isolation_level=None)
        self.reader.row_factory = sqlite3.Row
        self.trace: list[str] = []
        self.accepted: dict[str, tuple[str, str, int, int]] = {}   # mid -> text, surface, gen, seq
        self.refused: set[str] = set()
        self.history: dict[int, str] = {}
        self.handoffs: dict[str, dict] = {}
        self.ids: list[str] = []
        self.gen = 0
        self.uuid = ""
        self.n = 0
        self.check()

    # ------------------------------------------------------------------ plumbing
    def client(self, surface: str):
        c = self.clients.get(surface)
        if c is None:
            c = (self.rt.client(surface) if surface in ("mac", "pad")
                 else self.rt.device(self.device_id, self.key))
            self.clients[surface] = c
        return c

    def drop(self, surface: str) -> None:
        c = self.clients.pop(surface, None)
        if c is not None:
            c.close()

    def state(self) -> dict:
        """One consistent read of everything the invariants need."""
        r = self.reader
        r.execute("BEGIN")
        try:
            return {
                "presence": [dict(x) for x in r.execute(
                    "SELECT surface, home, generation FROM presence WHERE agent_id=?",
                    (AGENT,))],
                "handoffs": {x["id"]: dict(x) for x in r.execute(
                    "SELECT id, from_surface, to_surface, from_gen, to_gen, state, draft, "
                    "draft_state FROM handoffs WHERE agent_id=?", (AGENT,))},
                "messages": [dict(x) for x in r.execute(
                    "SELECT seq, role, content FROM messages WHERE conversation_id=? "
                    "ORDER BY seq", (CONVERSATION,))],
                "writes": {x["client_msg_id"]: dict(x) for x in r.execute(
                    "SELECT client_msg_id, surface, presence_gen, seq FROM surface_writes "
                    "WHERE agent_id=?", (AGENT,))},
                "uuid": r.execute("SELECT uuid FROM identity WHERE agent_id=?",
                                  (AGENT,)).fetchone()[0],
                "done_calls": r.execute("SELECT COUNT(*) FROM inference_calls WHERE "
                                        "status='done'").fetchone()[0],
            }
        finally:
            r.execute("ROLLBACK")

    def call(self, surface: str, kind: str, **fields) -> tuple[dict | None, str | None]:
        """One request. Return (data, None) or (None, refusal code). Any other failure,
        a dropped session included, is a protocol violation and propagates."""
        try:
            return self.client(surface).call(kind, **fields), None
        except GatewayError as e:
            assert e.code in REFUSALS, f"{kind} from {surface} was refused with {e.code}: {e}"
            return None, e.code

    def near(self, right: int) -> int:
        if self.rng.random() < 0.75:
            return right
        return max(0, right + self.rng.choice((-2, -1, 1, 2)))

    def pick_id(self, st: dict, open_first: bool = True) -> str:
        opened = [h for h in st["handoffs"].values() if h["state"] in (PREPARING, COMMITTED)]
        if opened and open_first and self.rng.random() < 0.8:
            return opened[0]["id"]
        return self.rng.choice(self.ids) if self.ids else "h-none"

    # ------------------------------------------------------------------ operations
    def op_send(self, st: dict) -> None:
        p = st["presence"][0]
        s = p["surface"] if self.rng.random() < 0.6 else self.rng.choice(self.surfaces)
        gen = self.near(p["generation"])
        roll = self.rng.random()
        if self.accepted and roll < 0.15:
            mid = self.rng.choice(sorted(self.accepted))            # an honest resend
            text = self.accepted[mid][0]
        elif self.accepted and roll < 0.22:
            mid = self.rng.choice(sorted(self.accepted))            # same id, other words
            text = self.accepted[mid][0] + " (edited)"
        else:
            self.n += 1
            mid, text = f"m{self.n}", f"message {self.n} from {s}"
        self.trace.append(f"send({mid}, {s}@{gen})")
        data, code = self.call(s, "send", conversation_id=CONVERSATION, client_msg_id=mid,
                               text=text, presence_gen=gen)
        self.trace[-1] += f" -> {code or 'ok'}"
        now = self.state()["presence"][0]
        if mid in self.accepted:
            first = self.accepted[mid]
            if text == first[0]:                                    # W3
                assert code is None and data["replayed"] and data["seq"] == first[3], \
                    f"the resend of {mid} was not answered like the first send"
            else:
                assert code == "invalid", f"{mid} with other text got {code}"
            return
        if code is None:
            assert not data["replayed"]
            self.accepted[mid] = (text, s, gen, data["seq"])
            self.refused.discard(mid)
        else:
            assert code == "stale_presence", f"a new send got {code}"
            self.refused.add(mid)
            unmoved = p == now and (s, gen) == (p["surface"], p["generation"])
            assert not unmoved, f"{s}@{gen} holds presence and its send was refused"   # W4

    def op_jack(self, st: dict) -> None:
        p = st["presence"][0]
        s = self.rng.choice(self.surfaces)
        to = "home" if s == p["surface"] and self.rng.random() < 0.6 else \
            self.rng.choice(("self", "home"))
        gen = self.near(p["generation"])
        if not self.ids or self.rng.random() < 0.85:
            self.ids.append(f"h{len(self.ids)}")
            hid = self.ids[-1]
        else:
            hid = self.rng.choice(self.ids)
        self.trace.append(f"jack({hid}, {s}@{gen}, {to})")
        data, code = self.call(s, "jack", handoff_id=hid, to=to, presence_gen=gen)
        self.trace[-1] += f" -> {code or 'ok'}"
        if code is None:
            assert data["to"] == (s if to == "self" else p["home"]), \
                f"jack {hid} was answered with a jack to {data['to']}"

    def op_ready_out(self, st: dict) -> None:
        hid = self.pick_id(st)
        h = st["handoffs"].get(hid)
        s = h["from_surface"] if h and self.rng.random() < 0.75 else \
            self.rng.choice(self.surfaces)
        gen = self.near(h["from_gen"] if h else st["presence"][0]["generation"])
        draft = self.rng.choice((None, None, "half typed", "on my way"))
        self.trace.append(f"ready_out({hid}, {s}@{gen}, {draft!r})")
        data, code = self.call(s, "ready_out", handoff_id=hid, presence_gen=gen, draft=draft)
        self.trace[-1] += f" -> {code or data['state']}"
        if code is None:                 # only the source at its generation is answered
            assert h is not None and (s, gen) == (h["from_surface"], h["from_gen"]), \
                f"ready_out for {hid} was answered to {s}@{gen}"
            if data["draft_carried"]:
                row = self.state()["handoffs"][hid]
                assert row["draft"] == draft and row["state"] in (COMMITTED, ACKED)

    def op_ack_in(self, st: dict) -> None:
        hid = self.pick_id(st)
        h = st["handoffs"].get(hid)
        s = h["to_surface"] if h and self.rng.random() < 0.75 else \
            self.rng.choice(self.surfaces)
        right = h["to_gen"] if h and h["to_gen"] else st["presence"][0]["generation"]
        gen = self.near(right)
        self.trace.append(f"ack_in({hid}, {s}@{gen})")
        data, code = self.call(s, "ack_in", handoff_id=hid, presence_gen=gen)
        self.trace[-1] += f" -> {code or 'ok'}"
        if code is None:                 # only the target at its generation is answered
            row = self.state()["handoffs"][hid]
            assert data["state"] == ACKED and row["state"] == ACKED
            assert (s, gen) == (row["to_surface"], row["to_gen"]), \
                f"ack_in for {hid} was answered to {s}@{gen}"

    def op_draft_ack(self, st: dict) -> None:
        p = st["presence"][0]
        mine = [h for h in st["handoffs"].values() if h["draft_state"] == "pending"
                and (h["to_surface"], h["to_gen"]) == (p["surface"], p["generation"])]
        hid = mine[0]["id"] if mine and self.rng.random() < 0.8 else \
            self.pick_id(st, open_first=False)
        h = st["handoffs"].get(hid)
        s = h["to_surface"] if h and self.rng.random() < 0.75 else \
            self.rng.choice(self.surfaces)
        gen = self.near(h["to_gen"] if h and h["to_gen"] else p["generation"])
        self.trace.append(f"draft_ack({hid}, {s}@{gen})")
        data, code = self.call(s, "draft_ack", handoff_id=hid, presence_gen=gen)
        self.trace[-1] += f" -> {code or data['draft_state']}"
        if code is None:
            row = self.state()["handoffs"][hid]
            assert (s, gen) == (row["to_surface"], row["to_gen"]) and row["state"] == ACKED

    def op_next(self, st: dict) -> None:
        """The step a well behaved surface takes next, so the histories get deep."""
        p = st["presence"][0]
        opened = [h for h in st["handoffs"].values() if h["state"] in (PREPARING, COMMITTED)]
        if not opened:
            self.ids.append(f"h{len(self.ids)}")
            hid = self.ids[-1]
            if p["surface"] != p["home"] and self.rng.random() < 0.5:
                s, to = p["surface"], "home"
            else:
                s, to = self.rng.choice([x for x in self.surfaces if x != p["surface"]]), "self"
            self.trace.append(f"jack({hid}, {s}@{p['generation']}, {to})")
            _, code = self.call(s, "jack", handoff_id=hid, to=to,
                                presence_gen=p["generation"])
        elif opened[0]["state"] == PREPARING:
            h = opened[0]
            draft = self.rng.choice((None, "half typed"))
            self.trace.append(f"ready_out({h['id']}, {h['from_surface']}@{h['from_gen']})")
            _, code = self.call(h["from_surface"], "ready_out", handoff_id=h["id"],
                                presence_gen=h["from_gen"], draft=draft)
        else:
            h = opened[0]
            self.trace.append(f"ack_in({h['id']}, {h['to_surface']}@{h['to_gen']})")
            _, code = self.call(h["to_surface"], "ack_in", handoff_id=h["id"],
                                presence_gen=h["to_gen"])
        self.trace[-1] += f" -> {code or 'ok'}"
        if code is not None:             # W4: only a move underneath can refuse it
            after = self.state()
            was = {k: h["state"] for k, h in st["handoffs"].items()}
            is_ = {k: h["state"] for k, h in after["handoffs"].items() if k in was}
            assert after["presence"][0] != p or was != is_, \
                f"the correct request {self.trace[-1]} was refused and nothing had moved"

    def op_drop(self, _st: dict) -> None:
        s = self.rng.choice(self.surfaces)
        self.trace.append(f"drop({s})")
        self.drop(s)                     # it reconnects the next time it has something to say

    def op_relaunch_app(self, _st: dict) -> None:
        s = self.rng.choice(self.surfaces)
        self.trace.append(f"relaunch_app({s})")
        self.drop(s)
        snap = self.client(s).call("snapshot")
        assert snap["you"] == s and snap["identity"]["uuid"] == self.uuid      # W6

    def op_hold_replies(self, _st: dict) -> None:
        if self.rng.random() < 0.5:
            self.trace.append("hold_replies()")
            self.rt.gate.close()
        else:
            self.trace.append("release_replies()")
            self.rt.gate.opened.set()

    def op_wait_out_a_deadline(self, _st: dict) -> None:
        dt = self.rng.choice((ACK_S + 0.15, PREPARE_S + 0.15))
        self.trace.append(f"sleep({dt})")
        time.sleep(dt)

    def op_relaunch_runtime(self, _st: dict) -> None:
        self.trace.append("relaunch_runtime()")
        for s in list(self.clients):
            self.drop(s)
        self.rt.close()
        # 0 drained, or 5 when the drain deadline cancelled a reply for the successor.
        assert self.rt.code in (0, 5) and self.rt.error is None, self.rt.logs[-5:]
        self.rt = Runtime(self.db, self.sock_dir, lan=True).start()

    OPS = ((op_next, 30), (op_send, 24), (op_jack, 8), (op_ready_out, 8), (op_ack_in, 8),
           (op_draft_ack, 5), (op_drop, 5), (op_relaunch_app, 5), (op_hold_replies, 3),
           (op_wait_out_a_deadline, 2), (op_relaunch_runtime, 2))

    def step(self) -> None:
        ops, weights = zip(*self.OPS, strict=True)
        self.rng.choices(ops, weights)[0](self, self.state())
        self.check()

    # ------------------------------------------------------------------ invariants
    def check(self) -> None:
        st = self.state()
        # W1
        assert len(st["presence"]) == 1
        p = st["presence"][0]
        assert p["surface"] in self.surfaces and p["home"] == "mac"
        assert p["generation"] >= self.gen, "the presence generation went backwards"
        self.gen = p["generation"]
        assert self.history.setdefault(p["generation"], p["surface"]) == p["surface"], \
            f"generation {p['generation']} changed hands"
        opened = [h for h in st["handoffs"].values() if h["state"] in (PREPARING, COMMITTED)]
        assert len(opened) <= 1, "two handoffs are open at once"
        gens = [h["to_gen"] for h in st["handoffs"].values() if h["to_gen"] is not None]
        assert len(gens) == len(set(gens)), "two handoffs share a generation"
        for hid, h in st["handoffs"].items():
            prev = self.handoffs.get(hid)
            if prev is not None:
                assert h["state"] in LEGAL[prev["state"]], \
                    f"{hid} moved {prev['state']} -> {h['state']}"
                assert all(h[k] == prev[k] for k in ("from_surface", "to_surface", "from_gen"))
                if prev["to_gen"] is not None:
                    assert (h["to_gen"], h["draft"]) == (prev["to_gen"], prev["draft"])
            if h["to_gen"] is not None:
                assert h["to_gen"] == h["from_gen"] + 1
                assert self.history.setdefault(h["to_gen"], h["to_surface"]) == h["to_surface"]
            assert self.history.setdefault(h["from_gen"], h["from_surface"]) == h["from_surface"]
        self.handoffs = st["handoffs"]

        # W2
        assert set(st["writes"]) == set(self.accepted), "the accepted writes differ"
        assert not self.refused & set(st["writes"]), "a refused message was written"
        by_seq = {m["seq"]: m for m in st["messages"]}
        for mid, (text, surface, gen, seq) in self.accepted.items():
            w = st["writes"][mid]
            assert (w["surface"], w["presence_gen"], w["seq"]) == (surface, gen, seq)
            assert self.history.get(gen, surface) == surface, \
                f"{mid} was accepted from {surface}@{gen}, but {self.history[gen]} held it"
            assert (by_seq[seq]["role"], by_seq[seq]["content"]) == ("user", text)

        # W5
        roles = [m["role"] for m in st["messages"]]
        assert [m["seq"] for m in st["messages"]] == list(range(len(roles)))
        assert roles[0] == "system" and roles.count("system") == 1
        assert roles.count("user") == len(self.accepted)
        assert ("assistant", "assistant") not in itertools.pairwise(roles), \
            "Stark answered twice in a row"
        assert roles.count("assistant") == st["done_calls"]

        # W6
        self.uuid = self.uuid or st["uuid"]
        assert st["uuid"] == self.uuid, "Stark's identity changed"

    def settle(self) -> None:
        """W7: every surface connected, replies released, deadlines behind us."""
        self.rt.gate.opened.set()
        for s in self.surfaces:
            self.client(s).call("ping")
        end = time.monotonic() + PREPARE_S + ACK_S + 10.0
        while time.monotonic() < end:
            st = self.state()
            roles = [m["role"] for m in st["messages"]]
            quiet = not any(h["state"] in (PREPARING, COMMITTED)
                            for h in st["handoffs"].values())
            if quiet and (roles[-1] == "assistant" or "user" not in roles):
                break
            time.sleep(0.05)
        self.check()
        st = self.state()
        assert not any(h["state"] in (PREPARING, COMMITTED) for h in st["handoffs"].values()), \
            "a handoff outlived its deadlines"
        roles = [m["role"] for m in st["messages"]]
        assert roles[-1] == "assistant" or "user" not in roles, "the newest message has no reply"

    def close(self) -> None:
        for s in list(self.clients):
            self.drop(s)
        self.reader.close()
        self.rt.close()


@pytest.mark.parametrize("seed", _seeds(), ids=lambda s: f"seed{s}")
def test_random_surface_sessions_keep_every_invariant(tmp_path, seed):
    wire = Wire(tmp_path / "runtime.db", seed)
    step = 0
    try:
        for step in range(STEPS):
            wire.step()
        wire.settle()
    except Exception as e:
        tail = "\n  ".join(wire.trace[-25:])
        logs = "\n  ".join(wire.rt.logs[-8:])
        raise AssertionError(
            f"seed {seed}, step {step}: {type(e).__name__}: {e}\n"
            f"replay: GAMESHARK_WIRE_FUZZ_SEEDS={seed} GAMESHARK_WIRE_FUZZ_STEPS={STEPS} "
            f"pytest tests/test_gateway_fuzz.py\nlast steps:\n  {tail}\nruntime log:\n  {logs}"
        ) from e
    finally:
        wire.close()
    states = {h["state"] for h in wire.handoffs.values()}
    assert ACKED in states and wire.accepted, "the run never completed a jack or a send"
