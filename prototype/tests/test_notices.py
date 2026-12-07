"""System notices: one authorization per committed event, fenced by presence.

A notice row is inserted in the same transaction as the feed row or the reply. The
surface that holds presence acks it; a stale generation cannot. A done notice is not
offered again after a restart, a reconnect, or a jack.
"""

from __future__ import annotations

import signal
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gameshark.gateway_client import GatewayError
from gameshark.github_client import FakeGitHubClient
from gameshark.notices import PENDING, count, feed_id
from gameshark.stark_chat import CONVERSATION
from gameshark.store import connect
from tests.gateway_runtime import Runtime, short_dir
from tests.test_gateway import gen
from tests.test_github_monitor import R1_KEY, build_monitor, watch

MONITOR_WORKER = Path(__file__).with_name("monitor_worker.py")
ACK_WORKER = Path(__file__).with_name("notice_ack_worker.py")
NOTICE = feed_id(R1_KEY)


def notices(db: Path) -> list[sqlite3.Row]:
    conn = connect(db)
    try:
        return conn.execute(
            "SELECT id, kind, status, acked_surface, acked_gen FROM system_notices ORDER BY id"
        ).fetchall()
    finally:
        conn.close()


def plant(db: Path, notice_id: str, body: str) -> None:
    conn = connect(db)
    conn.execute(
        "INSERT INTO system_notices(id, agent_id, kind, title, body, created, status) "
        "VALUES(?,?,?,?,?,?,?)",
        (notice_id, "stark", "feed", "Stark", body, 1.0, PENDING),
    )
    conn.close()


@pytest.fixture
def rt(tmp_path):
    r = Runtime(tmp_path / "runtime.db", short_dir()).start()
    yield r
    r.close()


def test_feed_event_notifies_once(paths, clock):
    client = FakeGitHubClient()
    sup = build_monitor(paths, clock, client)
    watch(sup)
    client.add_review("r1", ordinal=100, state="approved")
    sup.poll()
    sup.poll()                                          # the same review is not a second notice
    assert count(sup.conn, "stark") == 1
    assert count(sup.conn, "stark", PENDING) == 1
    assert notices(paths["runtime"])[0]["id"] == NOTICE
    client.add_review("r2", ordinal=101, state="approved")
    sup.poll()
    assert count(sup.conn, "stark") == 2
    sup.close()


def test_sigkill_then_restart_notifies_once(paths, tmp_path, clock):
    """Kill after the notice commits, and again after the ack. Each restart sees one row."""
    uuid_out = tmp_path / "uuid.txt"
    proc = subprocess.run(
        [sys.executable, str(MONITOR_WORKER), str(paths["runtime"]), str(uuid_out),
         "C_after_remote"],
        check=False, capture_output=True, timeout=30,
    )
    assert proc.returncode == -signal.SIGKILL, proc.stderr.decode()
    assert len(notices(paths["runtime"])) == 1
    assert notices(paths["runtime"])[0]["status"] == PENDING

    client = FakeGitHubClient()
    client.add_review("r1", ordinal=100, state="approved")
    sup = build_monitor(paths, clock, client)
    sup.poll()                                          # recovery must not insert another
    assert count(sup.conn, "stark") == 1
    assert sup.effect_status(R1_KEY) == "done"
    sup.stop()
    sup.close()

    proc = subprocess.run(
        [sys.executable, str(ACK_WORKER), str(paths["runtime"]), NOTICE],
        check=False, capture_output=True, timeout=30,
    )
    assert proc.returncode == -signal.SIGKILL, proc.stderr.decode()
    done = notices(paths["runtime"])
    assert len(done) == 1 and done[0]["status"] == "done"
    assert done[0]["acked_surface"] == "mac"

    sup = build_monitor(paths, clock, client)
    sup.poll()
    assert count(sup.conn, "stark") == 1
    assert count(sup.conn, "stark", PENDING) == 0
    sup.close()


def test_reply_notifies_once_and_reconnect_does_not_offer_it(rt):
    with rt.client() as c:
        c.call("sync", conversation_id=CONVERSATION, after_seq=-1)
        c.call("send", conversation_id=CONVERSATION, client_msg_id="m1", text="hello stark",
               presence_gen=gen(c))
        offered = c.wait_event("notices", lambda d: any(n["kind"] == "reply" for n in d["notices"]))
        note = next(n for n in offered["notices"] if n["kind"] == "reply")
        assert note["id"] == f"reply:{CONVERSATION}:2"
        assert note["title"] == "Stark"
        first = c.call("notify_ack", notice_id=note["id"], presence_gen=gen(c))
        assert first == {"notice_id": note["id"], "replayed": False}
        again = c.call("notify_ack", notice_id=note["id"], presence_gen=gen(c))
        assert again["replayed"] is True
    assert [r["status"] for r in notices(rt.db)] == ["done"]

    with rt.client() as c:
        assert c.call("snapshot")["notices"] == []
        c.call("sync", conversation_id=CONVERSATION, after_seq=-1)
    assert len(notices(rt.db)) == 1


def test_stale_presence_cannot_ack(rt):
    plant(rt.db, "feed:n1", "a review")
    with rt.client() as mac, rt.client(surface="phone") as phone:
        assert mac.call("snapshot")["notices"][0]["id"] == "feed:n1"
        assert phone.call("snapshot")["notices"] == []
        g = gen(mac)
        for stale in (g - 1, g + 1):
            with pytest.raises(GatewayError) as e:
                mac.call("notify_ack", notice_id="feed:n1", presence_gen=stale)
            assert e.value.code == "stale_presence"
        with pytest.raises(GatewayError) as e:
            phone.call("notify_ack", notice_id="feed:n1", presence_gen=g)
        assert e.value.code == "stale_presence"
        with pytest.raises(GatewayError) as e:
            mac.call("notify_ack", notice_id="missing", presence_gen=g)
        assert e.value.code == "invalid"
        assert mac.call("notify_ack", notice_id="feed:n1", presence_gen=g)["replayed"] is False
    assert notices(rt.db)[0]["status"] == "done"
    assert notices(rt.db)[0]["acked_gen"] == g


def test_only_the_holder_is_offered_a_notice_across_jack_in_and_out(rt):
    plant(rt.db, "feed:while-mac", "on the mac")
    with rt.client() as mac, rt.client(surface="phone") as phone:
        assert [n["id"] for n in mac.call("snapshot")["notices"]] == ["feed:while-mac"]
        assert phone.call("snapshot")["notices"] == []

        g = gen(phone)
        phone.call("jack", handoff_id="in", to="self", presence_gen=g)
        to_gen = mac.call("ready_out", handoff_id="in", presence_gen=g)["to_gen"]
        with pytest.raises(GatewayError) as e:
            mac.call("notify_ack", notice_id="feed:while-mac", presence_gen=g)
        assert e.value.code == "stale_presence"
        phone.call("ack_in", handoff_id="in", presence_gen=to_gen)
        assert [n["id"] for n in phone.call("snapshot")["notices"]] == ["feed:while-mac"]
        assert mac.call("snapshot")["notices"] == []
        assert phone.call("notify_ack", notice_id="feed:while-mac",
                          presence_gen=to_gen)["replayed"] is False

        g = gen(phone)
        phone.call("jack", handoff_id="out", to="home", presence_gen=g)
        back = phone.call("ready_out", handoff_id="out", presence_gen=g)["to_gen"]
        mac.call("ack_in", handoff_id="out", presence_gen=back)
        assert mac.call("snapshot")["notices"] == []
        assert phone.call("snapshot")["notices"] == []
        # The mac holds presence again. Acking the phone's notice does not re-authorize it.
        assert mac.call("notify_ack", notice_id="feed:while-mac",
                        presence_gen=back)["replayed"] is True

        plant(rt.db, "feed:while-mac-again", "back on the mac")
        assert [n["id"] for n in mac.call("snapshot")["notices"]] == ["feed:while-mac-again"]
        assert phone.call("snapshot")["notices"] == []
    rows = notices(rt.db)
    assert [(r["id"], r["status"], r["acked_surface"]) for r in rows] == [
        ("feed:while-mac", "done", "phone"),
        ("feed:while-mac-again", "pending", None),
    ]
