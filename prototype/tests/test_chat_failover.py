"""Stark's replies when the model misbehaves: what a surface sees, and what stays true.

test_openai_compat.py proves each transport failure maps to its typed error, and
test_inference_router.py proves the router's reaction to each error, both below the
conversation. test_live_inference.py shows two failures at the surface: a timeout and a
model that is down. This file closes the rest of that gap through the same path StarkMac
and Stark Pocket use (gateway, SurfaceAPI, chat adapter, executor, router, HTTP provider):

- every transient failure a server can produce mid reply (429, 5xx, a stream cut after
  partial text) shows as a waiting state that names the reason, then one complete reply;
- a mix of them exhausts the attempt cap into a durable failed state, and one retry
  answers once;
- the model changes in the middle of a conversation, local to cloud and back, and turn
  order, the single reply per turn, the ledger, and the memory budget all hold;
- that fallback is a policy decision, never a reflex: a local only conversation waits for
  its local model with a cloud provider configured and granted, and a revoked grant
  stops the fallback on the next call.

The local model is the loopback SSE fixture, so every byte crosses OpenAICompatProvider
as it would from SGLang. The cloud model is a FakeProvider with cloud locality: cloud
needs HTTPS to a non loopback host, which a deterministic test cannot have, and the
egress gate keys on locality alone.
"""

from __future__ import annotations

import sqlite3
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gameshark.authz import GrantStore
from gameshark.clock import Clock
from gameshark.inference import (
    Capabilities,
    FakeProvider,
    Locality,
    OpenAICompatProvider,
    Privacy,
    ProviderConfig,
)
from gameshark.inference.router import CLOUD_GRANT, GRANT_ADAPTER
from gameshark.inference.tracker import LoadPlan, TrackerPolicy
from gameshark.memory import HEADER as MEMORY_HEADER
from gameshark.stark_chat import CONVERSATION, SYSTEM
from gameshark.store import connect
from tests.gateway_runtime import Runtime, short_dir
from tests.helpers import AGENT
from tests.openai_fixture import OpenAIFixture, Reply, chunk, completion, sse

CHAT = "/v1/chat/completions"
JSON = {"Content-Type": "application/json"}
QUICK = TrackerPolicy(plans=(LoadPlan("probe", probe_timeout_s=0.3),), cooldown_s=0.3)
# Long enough that a surface polling its snapshot always sees the waiting state.
VISIBLE_RETRY_S = 0.6
PARTIAL = "half an ans"


@pytest.fixture
def fx():
    f = OpenAIFixture()
    yield f
    f.stop()


def local(fx: OpenAIFixture) -> ProviderConfig:
    p = OpenAICompatProvider("local", f"{fx.base}/v1", "m", 4096, max_concurrency=2,
                             read_idle_s=5.0)
    return ProviderConfig(p, fingerprint=p.config_fingerprint)


def cloud_model() -> FakeProvider:
    return FakeProvider("cloud", Capabilities("cloud-model", Locality.CLOUD, 4096))


def grant_cloud(db: Path) -> None:
    """The operator's durable egress grant, written before Stark starts."""
    conn = connect(db)
    try:
        GrantStore(conn, AGENT, Clock()).ensure_granted(GRANT_ADAPTER, frozenset({CLOUD_GRANT}))
    finally:
        conn.close()


def revoke_cloud(db: Path) -> None:
    conn = connect(db)
    try:
        GrantStore(conn, AGENT, Clock()).revoke(GRANT_ADAPTER, CLOUD_GRANT)
    finally:
        conn.close()


def query(db: Path, sql: str) -> list[tuple]:
    conn = sqlite3.connect(db)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def rows(db: Path) -> list[tuple]:
    return query(db, "SELECT seq, role, content FROM messages ORDER BY seq")


def roles(db: Path) -> list[str]:
    return [r[1] for r in rows(db)]


def calls(db: Path) -> list[tuple]:
    return query(db, "SELECT call_id, status, attempts, provider, degraded FROM "
                     "inference_calls ORDER BY created")


def ledger(db: Path) -> list[tuple]:
    return query(db, "SELECT call_id, attempt, provider, status FROM budget_ledger "
                     "ORDER BY call_id, attempt")


def wait_for(pred, timeout: float = 15.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if (v := pred()):
            return v
        time.sleep(0.02)
    raise AssertionError("condition never held")


def gen(c) -> int:
    return c.call("snapshot")["presence"]["generation"]


def send(c, mid: str, text: str) -> dict:
    return c.call("send", conversation_id=CONVERSATION, client_msg_id=mid, text=text,
                  presence_gen=gen(c))


def reply_state(c) -> dict | None:
    return c.call("snapshot")["activity"].get("reply")


def pushed(c) -> list[dict]:
    """Every conversation row pushed to this session so far."""
    return [r for e in c.events if e["kind"] == "messages" for r in e["data"]["rows"]]


def answered(db: Path, n: int) -> bool:
    r = roles(db)
    return len(r) == n and r[-1] == "assistant"


def call_id(seq: int, retry: int = 0) -> str:
    return f"call:{CONVERSATION}:{seq}" + (f":r{retry}" if retry else "")


# ---------------------------------------------------------------------- transient failures
CUT = Reply(parts=[sse(chunk(role="assistant", content=""), chunk(PARTIAL), done=False)])
FAULTS = [
    pytest.param(Reply(429, {**JSON, "Retry-After": "1"}, [b'{"error": "slow down"}']),
                 "RateLimited", id="429"),
    pytest.param(Reply(503, JSON, [b'{"error": "overloaded"}']), "ProviderUnavailable",
                 id="503"),
    pytest.param(Reply(500, JSON, [b'{"error": "boom"}']), "ProviderUnavailable", id="500"),
    pytest.param(CUT, "StreamInterrupted", id="cut-stream"),
]


@pytest.mark.parametrize("fault, error", FAULTS)
def test_a_transient_failure_shows_waiting_with_its_reason_then_one_reply(tmp_path, fx,
                                                                         fault, error):
    fx.routes[CHAT] = [fault, Reply(parts=[completion(["all", " good"])])]
    rt = Runtime(tmp_path / "runtime.db", short_dir(), providers=lambda: [local(fx)],
                 tracker_policy=QUICK, retry_s=VISIBLE_RETRY_S).start()
    try:
        with rt.client() as mac:
            mac.call("sync", conversation_id=CONVERSATION, after_seq=-1)
            sent_at = time.time()
            send(mac, "m1", "are you there?")
            waiting = wait_for(lambda: (r := reply_state(mac)) and r["state"] == "waiting"
                               and r)
            assert (waiting["seq"], waiting["error"]) == (1, error)
            # The surface can say when Stark tries again, and a 429 waits at least as long
            # as the server asked (the pushed time is rounded to a tenth of a second).
            floor = 1.0 if error == "RateLimited" else VISIBLE_RETRY_S
            assert waiting["retry_at"] - sent_at >= floor - 0.1
            assert roles(rt.db) == ["system", "user"]       # no partial text, no stand in
            wait_for(lambda: answered(rt.db, 3))
            wait_for(lambda: mac.call("ping") and len(pushed(mac)) >= 2)
            assert reply_state(mac) is None
            assert pushed(mac) == [{"seq": 1, "role": "user", "content": "are you there?"},
                                   {"seq": 2, "role": "assistant", "content": "all good"}]
    finally:
        rt.close()
    assert rows(rt.db)[1:] == [(1, "user", "are you there?"), (2, "assistant", "all good")]
    assert PARTIAL not in str(rows(rt.db))
    assert calls(rt.db) == [(call_id(1), "done", 2, "local", 0)]
    assert ledger(rt.db) == [(call_id(1), 1, "local", "lost"),
                             (call_id(1), 2, "local", "settled")]
    assert len(fx.chats()) == 2


def test_mixed_failures_exhaust_into_a_durable_failure_and_one_retry_answers(tmp_path, fx):
    fx.routes[CHAT] = [Reply(429, {**JSON, "Retry-After": "0"}, [b"{}"]),
                       Reply(503, JSON, [b"{}"]), CUT,
                       Reply(parts=[completion(["third", " time"])])]
    sock_dir = short_dir()

    def start() -> Runtime:
        return Runtime(tmp_path / "runtime.db", sock_dir, providers=lambda: [local(fx)],
                       tracker_policy=QUICK).start()

    rt = start()
    try:
        with rt.client() as mac:
            send(mac, "m1", "hello?")
            failed = wait_for(lambda: (r := reply_state(mac)) and r["state"] == "failed" and r)
            assert (failed["seq"], failed["error"]) == (1, "AttemptsExhausted")
    finally:
        rt.close()
    assert roles(rt.db) == ["system", "user"] and len(fx.chats()) == 3
    assert [r[3] for r in ledger(rt.db)] == ["lost", "lost", "lost"]

    rt = start()                                             # the failure outlives a restart
    try:
        with rt.client() as mac:
            assert reply_state(mac)["state"] == "failed"
            out = mac.call("retry_reply", conversation_id=CONVERSATION, seq=1,
                           presence_gen=gen(mac))
            assert (out["retry"], out["replayed"]) == (1, False)
            wait_for(lambda: answered(rt.db, 3))
    finally:
        rt.close()
    assert rows(rt.db)[-1] == (2, "assistant", "third time")
    assert PARTIAL not in str(rows(rt.db))
    assert [c[:3] for c in calls(rt.db)] == [(call_id(1), "failed", 3),
                                             (call_id(1, 1), "done", 1)]
    assert len(fx.chats()) == 4


# ---------------------------------------------------------------------- model switching
def numbered(fx: OpenAIFixture) -> None:
    """Answer each local request with its ordinal, so each turn's author is visible."""
    n = [0]

    def route(_body: dict) -> Reply:
        n[0] += 1
        return Reply(parts=[completion([f"local {n[0]}"])])
    fx.routes[CHAT] = route


def test_local_fails_mid_conversation_and_cloud_then_local_keep_one_ordered_history(
        tmp_path, fx):
    """Turn one on the local model, turn two on the cloud fallback after the local model
    starts failing, turn three back on the local model. One conversation, in order, one
    reply per turn, whichever model answered; private memory stays on the host."""
    numbered(fx)
    cloud = cloud_model()
    grant_cloud(tmp_path / "runtime.db")
    rt = Runtime(tmp_path / "runtime.db", short_dir(), tracker_policy=QUICK,
                 providers=lambda: [local(fx), ProviderConfig(cloud)],
                 privacy=Privacy.CLOUD_OK).start()
    try:
        with rt.client() as mac:
            mac.call("sync", conversation_id=CONVERSATION, after_seq=-1)
            mac.call("memory_remember", op_id="op1", text="My parking spot is B12",
                     presence_gen=gen(mac))
            send(mac, "m1", "one")
            wait_for(lambda: answered(rt.db, 3))

            fx.routes[CHAT] = Reply(503, JSON, [b'{"error": "gpu fell over"}'])
            send(mac, "m2", "two")
            wait_for(lambda: answered(rt.db, 5))
            cloud_text = rows(rt.db)[4][2]

            numbered(fx)                                     # the local server is back
            send(mac, "m3", "three")
            wait_for(lambda: answered(rt.db, 7))
            wait_for(lambda: mac.call("ping") and len(pushed(mac)) >= 6)
            assert reply_state(mac) is None
            # The surface got each row once, in order, and cannot tell models apart.
            assert [(r["seq"], r["role"]) for r in pushed(mac)] == [
                (1, "user"), (2, "assistant"), (3, "user"), (4, "assistant"),
                (5, "user"), (6, "assistant")]
    finally:
        rt.close()

    assert rows(rt.db) == [
        (0, "system", SYSTEM), (1, "user", "one"), (2, "assistant", "local 1"),
        (3, "user", "two"), (4, "assistant", cloud_text),
        (5, "user", "three"), (6, "assistant", "local 1")]
    # Who answered what: the fallback is recorded as degraded, the return is not.
    assert calls(rt.db) == [(call_id(1), "done", 1, "local", 0),
                            (call_id(3), "done", 2, "cloud", 1),
                            (call_id(5), "done", 1, "local", 0)]
    # The failed local attempt is charged once and nothing stays reserved.
    assert ledger(rt.db) == [(call_id(1), 1, "local", "settled"),
                             (call_id(3), 1, "local", "lost"),
                             (call_id(3), 2, "cloud", "settled"),
                             (call_id(5), 1, "local", "settled")]

    # The cloud model got the whole history in order, and no private memory.
    [seen] = cloud.invocations
    assert [(m.role.value, m.content) for m in seen.messages][1:] == [
        ("user", "one"), ("assistant", "local 1"), ("user", "two")]
    assert seen.messages[0].role.value == "system"
    assert "B12" not in " ".join(m.content for m in seen.messages)

    # Back on the local model: the cloud's turn is part of the context, and the memory
    # block is there again, once, within its own budget.
    back = fx.chats()[-1]["messages"]
    memory = [m["content"] for m in back if m["content"].startswith(MEMORY_HEADER)]
    assert len(memory) == 1 and "B12" in memory[0] and len(memory[0].encode()) <= 1024
    assert [(m["role"], m["content"]) for m in back
            if not m["content"].startswith(MEMORY_HEADER)][1:] == [
        ("user", "one"), ("assistant", "local 1"), ("user", "two"),
        ("assistant", cloud_text), ("user", "three")]


def test_a_local_only_conversation_waits_for_its_model_and_never_reaches_cloud(tmp_path):
    """The default. A cloud provider is configured and the egress grant is present, and
    the conversation is still local only: when the local server dies Stark waits, visibly,
    and answers when it returns. A dead local model is never a reason to send context out."""
    fx = OpenAIFixture()
    port = fx.port
    numbered(fx)
    cloud = cloud_model()
    grant_cloud(tmp_path / "runtime.db")
    rt = Runtime(tmp_path / "runtime.db", short_dir(), tracker_policy=QUICK,
                 providers=lambda: [local(fx), ProviderConfig(cloud)]).start()
    try:
        with rt.client() as mac:
            send(mac, "m1", "one")
            wait_for(lambda: answered(rt.db, 3))
            fx.stop()                                        # the local server is gone
            send(mac, "m2", "two")
            waiting = wait_for(lambda: (r := reply_state(mac)) and r["state"] == "waiting"
                               and r["error"] == "ModelUnavailable" and r)
            assert waiting["seq"] == 3
            time.sleep(1.0)                                  # several retry rounds pass
            assert not cloud.invocations and roles(rt.db)[-1] == "user"
            fx = OpenAIFixture(port=port)
            fx.routes[CHAT] = Reply(parts=[completion(["back", " home"])])
            wait_for(lambda: answered(rt.db, 5), timeout=20)
    finally:
        rt.close()
        fx.stop()
    assert not cloud.invocations
    assert rows(rt.db)[-1] == (4, "assistant", "back home")
    assert {c[3] for c in calls(rt.db)} == {"local"}


def test_revoking_the_cloud_grant_stops_the_fallback_on_the_next_call(tmp_path, fx):
    numbered(fx)
    cloud = cloud_model()
    grant_cloud(tmp_path / "runtime.db")
    rt = Runtime(tmp_path / "runtime.db", short_dir(), tracker_policy=QUICK,
                 providers=lambda: [local(fx), ProviderConfig(cloud)],
                 privacy=Privacy.CLOUD_OK).start()
    try:
        with rt.client() as mac:
            fx.routes[CHAT] = Reply(503, JSON, [b"{}"])
            send(mac, "m1", "one")
            wait_for(lambda: answered(rt.db, 3))             # cloud answered, by grant
            assert len(cloud.invocations) == 1

            revoke_cloud(rt.db)                              # the operator, mid run
            send(mac, "m2", "two")
            # The local model still fails and cloud is closed again: the reply runs out of
            # attempts on the local model alone and fails where the surface can see it.
            failed = wait_for(lambda: (r := reply_state(mac)) and r["state"] == "failed" and r)
            assert failed["error"] == "AttemptsExhausted"
            assert len(cloud.invocations) == 1 and roles(rt.db)[-1] == "user"

            numbered(fx)                                     # the local model is back
            mac.call("retry_reply", conversation_id=CONVERSATION, seq=3, presence_gen=gen(mac))
            wait_for(lambda: answered(rt.db, 5))
    finally:
        rt.close()
    assert len(cloud.invocations) == 1
    assert [c[3] for c in calls(rt.db) if c[1] == "done"] == ["cloud", "local"]
    assert {r[2] for r in ledger(rt.db) if r[0] != call_id(1)} == {"local"}
