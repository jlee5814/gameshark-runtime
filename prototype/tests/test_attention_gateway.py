"""Stark speaks up: the feed and attention on the wire (Phase 4.5A, runtime half).

A real update travels the whole path: a scripted GitHub answer, the PR monitor's poll,
the classifier, the effect journal, the feed row with its attention decision, and a
`feed` push to every live surface. The headless Mac and phone are the clients StarkMac
and Stark Pocket will be; what they may speak is exactly what feed_announce returns.
"""

from __future__ import annotations

import sqlite3
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gameshark import devices as dv
from gameshark.gateway_client import GatewayError, pair_device
from gameshark.github_client import Snapshot
from gameshark.stark_chat import CONVERSATION
from gameshark.store import connect
from gameshark.worker import enqueue_control
from tests.file_transport import check_run, review
from tests.gateway_runtime import Runtime, short_dir
from tests.helpers import AGENT

REPO, PR = "o/r", 7


class ScriptedGitHub:
    """A GitHub client whose answer the test edits between polls."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.reviews: list[dict] = []
        self.check_runs: list[dict] = []

    def add(self, *, reviews=(), check_runs=()) -> None:
        with self._lock:
            self.reviews = [*self.reviews, *reviews]
            self.check_runs = [*self.check_runs, *check_runs]

    def viewer(self) -> str:
        return "stark-owner"

    def snapshot(self, repo, pr, etags, head_sha, known=None, cursors=None) -> Snapshot:
        with self._lock:
            return Snapshot(pr={"number": pr, "state": "open", "merged": False,
                                "head": {"sha": "sha1"}},
                            reviews=list(self.reviews), check_runs=list(self.check_runs),
                            head_sha="sha1")


def start(db: Path, sock: Path, gh: ScriptedGitHub) -> Runtime:
    return Runtime(db, sock, github=gh, lan=True, poll_interval_s=0.05).start()


@pytest.fixture
def gh() -> ScriptedGitHub:
    return ScriptedGitHub()


@pytest.fixture
def rt(tmp_path, gh):
    r = start(tmp_path / "runtime.db", short_dir(), gh)
    conn = sqlite3.connect(r.db, timeout=5)
    try:
        with conn:
            enqueue_control(conn, AGENT, "github", "watch", {"repo": REPO, "pr": PR})
    finally:
        conn.close()
    yield r
    r.close()


def paired(rt: Runtime):
    conn = connect(rt.db)
    try:
        pid, secret = dv.create_pairing(conn, AGENT, "Jae's iPhone", time.time(), 300.0)
    finally:
        conn.close()
    return pair_device("127.0.0.1", rt.port, rt.identity.pin, pid, secret, "Jae's iPhone")


def gen(c) -> int:
    return c.call("snapshot")["presence"]["generation"]


def feed_with(c, pred) -> dict:
    """The first pushed feed view that satisfies pred."""
    return c.wait_event("feed", pred)


def has(kind: str, **want):
    def pred(view: dict) -> bool:
        return any(i["kind"] == kind and all(i[k] == v for k, v in want.items())
                   for i in view["items"])
    return pred


def item(view: dict, kind: str) -> dict:
    return next(i for i in view["items"] if i["kind"] == kind)


def claim(c, op: str, ids: list[int], g: int | None = None) -> dict:
    return c.call("feed_announce", op_id=op, ids=ids, presence_gen=gen(c) if g is None else g)


def jack_in(mac, phone, hid: str) -> int:
    g = gen(phone)
    phone.call("jack", handoff_id=hid, to="self", presence_gen=g)
    out = mac.call("ready_out", handoff_id=hid, presence_gen=g, draft=None)
    phone.call("ack_in", handoff_id=hid, presence_gen=out["to_gen"])
    return out["to_gen"]


def refused(c, kind: str, **fields) -> str:
    with pytest.raises(GatewayError) as e:
        c.call(kind, **fields)
    return e.value.code


# ---------------------------------------------------------------------- the feed arrives
def test_snapshot_advertises_the_feed_and_the_default_attention(rt):
    with rt.client() as mac:
        snap = mac.call("snapshot")
        assert "feed" in snap["features"]
        assert snap["feed"] == {"unread": 0, "urgent": 0}
        assert snap["attention"] == {"mode": "urgent", "effective": "urgent",
                                     "quiet_until": None}
        assert mac.call("feed") == {"unread": 0, "urgent": 0, "items": [],
                                    "attention": snap["attention"]}


def test_a_ci_failure_reaches_every_surface_and_only_the_holder_speaks_it_once(rt, gh):
    device_id, _surface, key = paired(rt)
    with rt.client() as mac, rt.device(device_id, key) as phone:
        gh.add(check_runs=[check_run(1, "failure")])
        views = [feed_with(c, has("ci_failure")) for c in (mac, phone)]
        assert views[0] == views[1]                              # the same view everywhere
        fail = item(views[0], "ci_failure")
        assert (fail["priority"], fail["interrupt"], fail["announced"]) == ("urgent", True,
                                                                           False)
        assert (fail["repo"], fail["pr"], views[0]["unread"], views[0]["urgent"]) == (
            REPO, PR, 1, 1)

        assert refused(phone, "feed_announce", op_id="p1", ids=[fail["id"]],
                       presence_gen=gen(phone)) == "stale_presence"     # N2: a ghost
        assert claim(mac, "m1", [fail["id"]]) == {"announce": [fail["id"]],
                                                  "replayed": False}
        assert claim(mac, "m1", [fail["id"]]) == {"announce": [fail["id"]],
                                                  "replayed": True}       # a lost answer
        assert claim(mac, "m2", [fail["id"]]) == {"announce": [], "replayed": False}   # N1

        for c in (mac, phone):                                   # everyone sees it was spoken
            spoken = item(feed_with(c, has("ci_failure", announced=True)), "ci_failure")
            assert (spoken["interrupt"], spoken["read"]) == (False, False)   # N4: still unread


def test_an_approval_waits_in_the_feed_under_the_default_mode(rt, gh):
    with rt.client() as mac:
        gh.add(reviews=[review(1, "approved")])
        view = feed_with(mac, has("new_review"))
        ok = item(view, "new_review")
        assert (ok["priority"], ok["interrupt"]) == ("normal", False)
        assert (view["unread"], view["urgent"]) == (1, 0)
        assert claim(mac, "m1", [ok["id"]])["announce"] == []


def test_updates_never_enter_the_conversation_or_start_a_reply(rt, gh):
    with rt.client() as mac:
        gh.add(check_runs=[check_run(1, "failure")], reviews=[review(1, "approved")])
        view = feed_with(mac, lambda v: v["unread"] == 2)
        claim(mac, "m1", [i["id"] for i in view["items"]])
        mac.call("feed_ack", all=True, presence_gen=gen(mac))
        assert mac.call("sync", conversation_id=CONVERSATION, after_seq=0)["rows"] == []
    conn = sqlite3.connect(rt.db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM inference_calls").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1   # the system row
    finally:
        conn.close()


# ---------------------------------------------------------------------- attention
def test_any_surface_may_quiet_stark_and_quiet_wins(rt, gh):
    device_id, _surface, key = paired(rt)
    with rt.client() as mac, rt.device(device_id, key) as phone:
        gh.add(check_runs=[check_run(1, "failure")])
        early = item(feed_with(mac, has("ci_failure")), "ci_failure")

        out = phone.call("attention_set", op_id="q1", quiet_for_s=120)   # the ghost may
        assert out["attention"]["effective"] == "quiet" and out["replayed"] is False
        assert out["attention"]["mode"] == "urgent"
        assert phone.call("attention_set", op_id="q1", quiet_for_s=120)["replayed"] is True
        assert feed_with(mac, lambda v: v["attention"]["effective"] == "quiet")

        assert claim(mac, "m1", [early["id"]])["announce"] == []          # N3: already waiting
        gh.add(check_runs=[check_run(2, "failure", name="lint")])
        view = feed_with(mac, lambda v: v["urgent"] == 2)
        assert [i["interrupt"] for i in view["items"]] == [True, False]   # N3: arriving now

        assert mac.call("attention_set", op_id="q2", mode="all")["attention"] == {
            "mode": "all", "effective": "all", "quiet_until": None}
        gh.add(reviews=[review(1, "approved")])
        assert item(feed_with(mac, has("new_review")), "new_review")["interrupt"] is True
        assert claim(mac, "m2", [early["id"]])["announce"] == [early["id"]]   # quiet is over


def test_after_a_jack_the_new_holder_speaks_only_what_nobody_spoke(rt, gh):
    device_id, _surface, key = paired(rt)
    with rt.client() as mac, rt.device(device_id, key) as phone:
        gh.add(check_runs=[check_run(1, "failure")])
        first = item(feed_with(mac, has("ci_failure")), "ci_failure")
        assert claim(mac, "m1", [first["id"]])["announce"] == [first["id"]]

        g = jack_in(mac, phone, "in1")
        gh.add(reviews=[review(1, "changes_requested")])
        view = feed_with(phone, has("change_request"))
        assert [i["id"] for i in view["items"] if i["interrupt"]] == [
            item(view, "change_request")["id"]]
        ids = [i["id"] for i in view["items"]]
        assert refused(mac, "feed_announce", op_id="m2", ids=ids,
                       presence_gen=g - 1) == "stale_presence"
        assert claim(phone, "p1", ids, g)["announce"] == [item(view, "change_request")["id"]]


# ---------------------------------------------------------------------- acknowledging
def test_only_the_holder_acknowledges_and_every_surface_sees_it(rt, gh):
    device_id, _surface, key = paired(rt)
    with rt.client() as mac, rt.device(device_id, key) as phone:
        gh.add(check_runs=[check_run(1, "failure")], reviews=[review(1, "approved")])
        view = feed_with(phone, lambda v: v["unread"] == 2)
        fail = item(view, "ci_failure")
        assert refused(phone, "feed_ack", ids=[fail["id"]],
                       presence_gen=gen(phone)) == "stale_presence"
        assert refused(mac, "feed_ack", ids=[fail["id"]],
                       presence_gen=gen(mac) + 1) == "stale_presence"
        assert mac.call("feed", include_read=False)["unread"] == 2

        assert mac.call("feed_ack", ids=[fail["id"]], presence_gen=gen(mac)) == {
            "acked": 1, "unread": 1, "urgent": 0}
        assert mac.call("feed_ack", ids=[fail["id"]], presence_gen=gen(mac))["acked"] == 0
        left = feed_with(phone, lambda v: v["unread"] == 1)
        assert [i["kind"] for i in left["items"]] == ["new_review"]
        assert mac.call("feed_ack", all=True, presence_gen=gen(mac))["unread"] == 0
        assert feed_with(phone, lambda v: v["unread"] == 0)["items"] == []
        history = mac.call("feed", include_read=True)
        assert [(i["kind"], i["read"]) for i in history["items"]] == [
            ("ci_failure", True), ("new_review", True)]


BAD_FRAMES = [
    ("feed", {"include_read": "yes"}),
    ("feed_ack", {"presence_gen": 1}),
    ("feed_ack", {"presence_gen": 1, "ids": []}),
    ("feed_ack", {"presence_gen": 1, "ids": [1], "all": True}),
    ("feed_ack", {"presence_gen": 1, "all": False}),
    ("feed_ack", {"presence_gen": 1, "ids": [0]}),
    ("feed_ack", {"presence_gen": 1, "ids": ["1"]}),
    ("feed_ack", {"presence_gen": 1, "ids": list(range(1, 102))}),
    ("feed_ack", {"ids": [1]}),
    ("feed_announce", {"presence_gen": 1, "ids": [1]}),
    ("feed_announce", {"presence_gen": 1, "op_id": "bad id", "ids": [1]}),
    ("feed_announce", {"presence_gen": 1, "op_id": "o1"}),
    ("feed_announce", {"op_id": "o1", "ids": [True]}),
    ("attention_set", {"op_id": "o1"}),
    ("attention_set", {"op_id": "o1", "mode": "all", "quiet_for_s": 60}),
    ("attention_set", {"op_id": "o1", "mode": "loud"}),
    ("attention_set", {"op_id": "o1", "quiet_for_s": 0}),
    ("attention_set", {"op_id": "o1", "quiet_for_s": "60"}),
    ("attention_set", {"op_id": "o1", "quiet_for_s": 10**9}),
    ("attention_set", {"mode": "quiet"}),
]


def test_frames_are_schema_checked_and_change_nothing(rt):
    with rt.client() as mac:
        for kind, fields in BAD_FRAMES:
            assert refused(mac, kind, **fields) == "invalid", (kind, fields)
            assert mac.call("ping")["pong"] is True, (kind, fields)   # the session survives
        assert mac.call("snapshot")["attention"] == {
            "mode": "urgent", "effective": "urgent", "quiet_until": None}
    conn = sqlite3.connect(rt.db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM attention_ops").fetchone()[0] == 0
    finally:
        conn.close()


def test_a_reused_attention_op_with_another_setting_is_refused(rt):
    with rt.client() as mac:
        mac.call("attention_set", op_id="o1", mode="quiet")
        assert refused(mac, "attention_set", op_id="o1", mode="all") == "invalid"
        assert mac.call("snapshot")["attention"]["mode"] == "quiet"


# ---------------------------------------------------------------------- durability
def test_mode_claims_and_unread_updates_survive_a_restart(tmp_path, gh):
    db, sock = tmp_path / "runtime.db", short_dir()
    rt = start(db, sock, gh)
    try:
        conn = sqlite3.connect(db, timeout=5)
        with conn:
            enqueue_control(conn, AGENT, "github", "watch", {"repo": REPO, "pr": PR})
        conn.close()
        with rt.client() as mac:
            gh.add(check_runs=[check_run(1, "failure")], reviews=[review(1, "approved")])
            view = feed_with(mac, lambda v: v["unread"] == 2)
            fail = item(view, "ci_failure")
            assert claim(mac, "m1", [fail["id"]])["announce"] == [fail["id"]]
            mac.call("attention_set", op_id="o1", mode="all")
    finally:
        rt.close()

    rt = start(db, sock, gh)
    try:
        with rt.client() as mac:
            snap = mac.call("snapshot")                           # a reconnecting surface
            assert snap["feed"] == {"unread": 2, "urgent": 1}
            assert snap["attention"]["mode"] == "all"
            view = mac.call("feed")
            assert item(view, "ci_failure")["announced"] is True
            assert [i["interrupt"] for i in view["items"]] == [False, False]
            assert claim(mac, "m1", [fail["id"]]) == {"announce": [fail["id"]],
                                                      "replayed": True}
            assert claim(mac, "m9", [i["id"] for i in view["items"]])["announce"] == []
            time.sleep(0.3)                                       # more polls: no duplicate
            assert mac.call("feed")["unread"] == 2
    finally:
        rt.close()


def test_the_operator_cli_sets_and_shows_attention(tmp_path, capsys):
    import stark

    db = tmp_path / "r.db"
    assert stark.main(["--db", str(db), "attention"]) == 0
    assert "attention urgent (standing urgent)" in capsys.readouterr().out
    assert stark.main(["--db", str(db), "attention", "quiet", "--for", "2h"]) == 0
    assert "attention:quiet:mode=urgent:quiet_until=" in capsys.readouterr().out
    stark.main(["--db", str(db), "attention", "show"])
    assert "attention quiet (standing urgent, quiet until " in capsys.readouterr().out
    stark.main(["--db", str(db), "attention", "all"])
    stark.main(["--db", str(db), "attention"])
    assert "attention all (standing all)" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        stark.main(["--db", str(db), "attention", "urgent", "--for", "1h"])
    with pytest.raises(SystemExit):
        stark.main(["--db", str(db), "attention", "quiet", "--for", "soon"])


@pytest.mark.parametrize("text, seconds", [("90", 90), ("45s", 45), ("30m", 1800),
                                           ("2h", 7200), ("1d", 86400), ("1.5h", 5400)])
def test_durations_parse(text, seconds):
    import stark

    assert stark.duration(text) == seconds
