"""The effect journal against a write destination over real HTTP.

test_recovery.py proves crash points A to D against a destination that is a SQLite file.
Here the destination is an HTTP receiver in another thread or another process, so a
request can land while its answer is lost, and the receiver's own guarantees vary. The
tests pin the failure boundary: which outcomes the runtime guarantees alone, which need
the receiver to deduplicate, look up, or enforce the fence, and where a duplicate or a
false block is the documented price.

A consequence is a row in the receiver's ledger, never a request count. A restart is a
fresh supervisor on the same database; the SIGKILL tests use a real subprocess.
"""

from __future__ import annotations

import math
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gameshark.errors import CrashInjected, FencedError, StaleFenceRejected
from gameshark.inference.openai_compat import default_connect
from gameshark.supervisor import AgentSupervisor
from sims.game import GameAdapter, GameSimulator
from sims.webhook import (
    REFUSED_RETRY_AFTER,
    Contract,
    WebhookAdapter,
    WebhookClient,
    op_key,
    webhook_event,
)
from tests.helpers import AGENT, HOST, game_event, game_op, game_remote
from tests.webhook_fixture import Fault, WebhookFixture

WORKER = Path(__file__).with_name("webhook_worker.py")
EVENT = webhook_event("build", "42", {"state": "green"})
KEY = op_key("build", "42")

BOTH = Contract(dedups=True, lookup=True)
DEDUP_ONLY = Contract(dedups=True, lookup=False)
LOOKUP_ONLY = Contract(dedups=False, lookup=True)
NEITHER = Contract(dedups=False, lookup=False)
CONTRACTS = [BOTH, DEDUP_ONLY, LOOKUP_ONLY, NEITHER]


def name(c: Contract) -> str:
    return {BOTH: "dedup+lookup", DEDUP_ONLY: "dedup", LOOKUP_ONLY: "lookup",
            NEITHER: "neither"}[c]


@pytest.fixture
def fx():
    f = WebhookFixture()
    yield f
    f.stop()


def serve(fx: WebhookFixture, contract: Contract) -> WebhookFixture:
    """Make the receiver behave exactly as the contract declares."""
    fx.dedups, fx.lookup = contract.dedups, contract.lookup
    return fx


def boot(paths, fx, contract: Contract, *, clock=None, crash_at=None, owner: str = HOST,
         ttl: float = 30.0, connect=None, game: bool = False,
         refusal_limit: int = 3) -> AgentSupervisor:
    sup = AgentSupervisor(db_path=paths["runtime"], agent_id=AGENT, owner_token=owner,
                          clock=clock, crash_at=crash_at, lease_ttl_s=ttl,
                          refusal_limit=refusal_limit)
    sup.add_adapter(WebhookAdapter(WebhookClient(fx.url, timeout_s=2.0, _connect=connect),
                                   contract))
    if game:
        sup.add_adapter(GameAdapter(GameSimulator(paths["game"])))
    sup.start()
    return sup


def redeliver(sup: AgentSupervisor) -> list[str]:
    """Hand back every deferred event now, whatever its retry time."""
    return sup.router.redeliver_due(now=math.inf)


def state(sup: AgentSupervisor) -> tuple[str | None, str | None, str | None]:
    return (sup.effect_status(KEY), sup.responsibility_state(KEY),
            sup.router.status(EVENT["event_id"]))


DONE = ("done", "done", "acked")
BLOCKED = ("blocked", "blocked", "dead")


# ---------------------------------------------------------------------- the clean path
def test_one_delivery_carries_its_key_and_fence(paths, clock, fx):
    sup = boot(paths, fx, BOTH, clock=clock)
    assert sup.submit(EVENT) == "acked"
    assert state(sup) == DONE
    [d] = fx.deliveries
    assert (d.key, d.fence, d.body) == (KEY, sup.generation, {"state": "green"})
    post = next(h for m, _, h in fx.requests if m == "POST")
    assert post["Idempotency-Key"] == KEY and post["X-GameShark-Fence"] == "1"
    assert sup.journal._get(KEY)["external_id"] == d.id      # the receiver's own id
    sup.close()


def test_a_repeated_event_sends_nothing_more(paths, clock, fx):
    sup = boot(paths, fx, BOTH, clock=clock)
    sup.submit(EVENT)
    assert sup.submit(EVENT) == "duplicate"
    sup.close()
    sup = boot(paths, fx, BOTH, clock=clock)                 # and nothing replays
    assert (fx.count(KEY), fx.posts()) == (1, 1)
    sup.close()


# ---------------------------------------------------------------------- crash points
# After a crash at each journal point and one restart: (deliveries, POSTs, final state).
EXPECT = {
    #                A_before_intent  B_after_intent    C_after_remote    D_after_done
    BOTH:        [(1, 1, DONE),    (1, 1, DONE),     (1, 1, DONE),     (1, 1, DONE)],
    DEDUP_ONLY:  [(1, 1, DONE),    (1, 1, DONE),     (1, 2, DONE),     (1, 1, DONE)],
    LOOKUP_ONLY: [(1, 1, DONE),    (1, 1, DONE),     (1, 1, DONE),     (1, 1, DONE)],
    # Neither: an intent that outlived its process cannot be confirmed, so it blocks. At
    # B that is a false block (nothing was sent); at C it is the only safe answer.
    NEITHER:     [(1, 1, DONE),    (0, 0, BLOCKED),  (1, 1, BLOCKED),  (1, 1, DONE)],
}
LABELS = ["A_before_intent", "B_after_intent", "C_after_remote", "D_after_done"]
CASES = [pytest.param(c, label, EXPECT[c][i], id=f"{name(c)}-{label[0]}")
         for c in CONTRACTS for i, label in enumerate(LABELS)]


@pytest.mark.parametrize("contract, label, expected", CASES)
def test_crash_point_then_restart_never_duplicates(paths, clock, fx, contract, label,
                                                   expected):
    serve(fx, contract)
    sup1 = boot(paths, fx, contract, clock=clock, crash_at={label})
    with pytest.raises(CrashInjected):
        sup1.submit(EVENT)
    landed = fx.count(KEY)
    assert landed == (1 if label in ("C_after_remote", "D_after_done") else 0)
    sup1.close()

    sup2 = boot(paths, fx, contract, clock=clock)
    deliveries, posts, final = expected
    assert (fx.count(KEY), fx.posts(), state(sup2)) == (deliveries, posts, final)
    sup2.close()

    sup3 = boot(paths, fx, contract, clock=clock)            # a second restart is quiet
    assert (fx.count(KEY), fx.posts(), state(sup3)) == (deliveries, posts, final)
    sup3.close()


# ---------------------------------------------------------------------- real SIGKILL
def spawn(paths, fx, contract: Contract, label: str, tmp_path) -> tuple[subprocess.Popen, Path]:
    uuid_out = tmp_path / "uuid.txt"
    proc = subprocess.Popen(
        [sys.executable, str(WORKER), str(paths["runtime"]), fx.url,
         str(int(contract.dedups)), str(int(contract.lookup)), label, str(uuid_out)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return proc, uuid_out


@pytest.mark.parametrize("contract", CONTRACTS, ids=name)
def test_sigkill_after_the_2xx_and_before_the_local_commit(paths, fx, contract, tmp_path):
    """The receiver answered 2xx and the sender read it; SIGKILL lands before the journal
    records the outcome. Durable state at death: one delivery remote, intent pending local."""
    serve(fx, contract)
    proc, uuid_out = spawn(paths, fx, contract, "C_after_remote", tmp_path)
    _, err = proc.communicate(timeout=30)
    assert proc.returncode == -signal.SIGKILL, err.decode()
    assert (fx.count(KEY), fx.posts()) == (1, 1)

    sup = boot(paths, fx, contract)
    assert sup.identity.uuid == uuid_out.read_text(encoding="utf8")
    deliveries, posts, final = EXPECT[contract][LABELS.index("C_after_remote")]
    assert (fx.count(KEY), fx.posts(), state(sup)) == (deliveries, posts, final)
    sup.close()


@pytest.mark.parametrize("contract", CONTRACTS, ids=name)
def test_sigkill_while_the_request_is_in_flight(paths, fx, contract, tmp_path):
    """The receiver applied the delivery and has not answered; the sender dies waiting.
    No crash label reaches this window: the sender never learns the request landed."""
    serve(fx, contract)
    fx.faults.append(Fault("hold"))
    proc, uuid_out = spawn(paths, fx, contract, "none", tmp_path)
    try:
        assert fx.applied.wait(20), "the delivery never reached the receiver"
        proc.send_signal(signal.SIGKILL)
        proc.wait(timeout=10)
    finally:
        fx.release.set()
        if proc.poll() is None:
            proc.kill()
    assert proc.returncode == -signal.SIGKILL
    assert fx.count(KEY) == 1

    sup = boot(paths, fx, contract)
    assert sup.identity.uuid == uuid_out.read_text(encoding="utf8")
    deliveries, posts, final = EXPECT[contract][LABELS.index("C_after_remote")]
    assert (fx.count(KEY), fx.posts(), state(sup)) == (deliveries, posts, final)
    sup.close()


# ---------------------------------------------------------------------- the boundary
def test_a_lagging_lookup_without_dedup_duplicates(paths, clock, fx):
    """The documented limit, pinned so it cannot change unnoticed: with no deduplication,
    exactly once rests on a lookup that reads its own writes. When the lookup lags, the
    runtime is told ABSENT, sends again, and the receiver applies it twice."""
    serve(fx, LOOKUP_ONLY)
    sup1 = boot(paths, fx, LOOKUP_ONLY, clock=clock, crash_at={"C_after_remote"})
    with pytest.raises(CrashInjected):
        sup1.submit(EVENT)
    sup1.close()

    fx.lookup_lags = True
    sup2 = boot(paths, fx, LOOKUP_ONLY, clock=clock)
    assert state(sup2) == DONE
    assert fx.count(KEY) == 2                                # the duplicate
    sup2.close()


def test_the_same_lag_is_harmless_when_the_receiver_deduplicates(paths, clock, fx):
    serve(fx, BOTH)
    sup1 = boot(paths, fx, BOTH, clock=clock, crash_at={"C_after_remote"})
    with pytest.raises(CrashInjected):
        sup1.submit(EVENT)
    sup1.close()

    fx.lookup_lags = True
    sup2 = boot(paths, fx, BOTH, clock=clock)
    assert state(sup2) == DONE
    assert (fx.count(KEY), fx.posts()) == (1, 2)             # sent twice, applied once
    sup2.close()


def test_a_lookup_declared_but_missing_blocks_before_anything_is_sent(paths, clock, fx):
    """A bare 404 from a route the receiver does not have is not proof of absence. The
    misdeclared contract fails closed on first use, with nothing delivered."""
    fx.dedups, fx.lookup = False, False
    sup = boot(paths, fx, LOOKUP_ONLY, clock=clock)
    assert sup.submit(EVENT) == "escalated"
    assert state(sup) == BLOCKED
    assert (fx.count(KEY), fx.posts(), fx.gets()) == (0, 0, 1)
    sup.close()


# ---------------------------------------------------------------------- outages are not ambiguity
@pytest.mark.parametrize("contract, final, deliveries", [
    (BOTH, DONE, 1), (DEDUP_ONLY, DONE, 1), (LOOKUP_ONLY, DONE, 1), (NEITHER, BLOCKED, 1),
], ids=["dedup+lookup", "dedup", "lookup", "neither"])
def test_an_answer_lost_in_flight_reconciles_without_a_restart(paths, clock, fx, contract,
                                                              final, deliveries):
    serve(fx, contract)
    fx.faults.append(Fault("drop"))                          # applied, then the socket dies
    sup = boot(paths, fx, contract, clock=clock)
    assert sup.submit(EVENT) == "deferred"
    assert state(sup) == ("pending", "active", "pending")
    assert fx.count(KEY) == 1

    assert redeliver(sup) == ["acked" if final == DONE else "escalated"]
    assert (state(sup), fx.count(KEY)) == (final, deliveries)
    sup.close()


def test_a_503_defers_by_retry_after_and_then_delivers_once(paths, clock, fx):
    fx.faults.append(Fault("status", 503, {"Retry-After": "7"}))
    sup = boot(paths, fx, BOTH, clock=clock)
    t0 = time.monotonic()
    assert sup.submit(EVENT) == "deferred"
    assert state(sup) == ("pending", "active", "pending") and fx.count(KEY) == 0
    assert sup.router.redeliver_due(now=t0 + 6.5) == []      # not before the receiver said
    assert sup.router.redeliver_due(now=time.monotonic() + 7.5) == ["acked"]
    assert (state(sup), fx.count(KEY), fx.posts()) == (DONE, 1, 2)
    sup.close()


def flaky_connect(failures: int):
    """A connect that is refused `failures` times: no byte of those requests is sent."""
    left = [failures]

    def connect(endpoint, timeout):
        conn = default_connect(endpoint, timeout)
        if left[0] > 0:
            left[0] -= 1

            def refuse() -> None:
                raise ConnectionRefusedError("scripted")
            conn.connect = refuse
        return conn
    return connect


def test_a_refused_connection_never_blocks_even_the_weakest_receiver(paths, clock, fx):
    """Neither dedup nor lookup, and the receiver is down for the first two attempts. A
    connection that never opened sent nothing, so retrying is provably safe: no block."""
    serve(fx, NEITHER)
    sup = boot(paths, fx, NEITHER, clock=clock, connect=flaky_connect(2))
    assert sup.submit(EVENT) == "deferred"
    assert redeliver(sup) == ["deferred"]
    assert fx.requests == []
    assert redeliver(sup) == ["acked"]
    assert (state(sup), fx.count(KEY), fx.posts()) == (DONE, 1, 1)
    sup.close()


def test_that_knowledge_dies_with_the_process(paths, clock, fx):
    """The same refused connection, then a restart: the new process cannot know nothing was
    sent, so the weakest receiver blocks. Conservative, never a duplicate."""
    serve(fx, NEITHER)
    sup1 = boot(paths, fx, NEITHER, clock=clock, connect=flaky_connect(1))
    assert sup1.submit(EVENT) == "deferred"
    sup1.close()
    sup2 = boot(paths, fx, NEITHER, clock=clock)
    assert (state(sup2), fx.count(KEY), fx.posts()) == (BLOCKED, 0, 0)
    sup2.close()


def test_a_receiver_down_at_restart_does_not_stop_recovery_or_other_duties(paths, clock, fx):
    """Delivered, then killed before the outcome was journaled, and the receiver is down
    when Stark restarts. Start must succeed, guess nothing, keep serving its other duty,
    and finish the delivery exactly once when the receiver returns."""
    sup1 = boot(paths, fx, BOTH, clock=clock, crash_at={"C_after_remote"})
    with pytest.raises(CrashInjected):
        sup1.submit(EVENT)
    sup1.close()

    fx.down = True
    sup2 = boot(paths, fx, BOTH, clock=clock, game=True)     # start() does not raise
    assert state(sup2) == ("pending", "active", "pending")
    report = sup2.recover()
    assert report["reconciled_effects"] == [f"{KEY}:unavailable"]
    assert report["replayed_events"] == ["deferred"]
    assert sup2.submit(game_event()) == "acked"              # another adapter still works
    assert game_remote(paths).move_count(game_op()) == 1

    fx.down = False
    assert redeliver(sup2) == ["acked"]
    assert (state(sup2), fx.count(KEY), fx.posts()) == (DONE, 1, 1)
    sup2.close()


def test_a_definite_refusal_delivers_nothing_and_retries_slowly(paths, clock, fx):
    """A 400 is one countable refusal. Under the limit the effect stays pending and the
    event waits out the slow retry; it is not dead-lettered yet."""
    fx.faults.append(Fault("status", 400))
    sup = boot(paths, fx, BOTH, clock=clock)
    t0 = time.monotonic()
    assert sup.submit(EVENT) == "deferred"
    assert fx.count(KEY) == 0
    assert sup.effect_status(KEY) == "pending"
    assert sup.journal._get(KEY)["refusal_count"] == 1
    assert sup.router.redeliver_due(now=t0 + REFUSED_RETRY_AFTER - 1) == []
    sup.close()


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_a_redirect_blocks_and_is_never_followed(paths, clock, fx, status):
    """A 3xx is ambiguous. The client does not follow it, and the effect blocks."""
    other = WebhookFixture()
    try:
        fx.faults.append(Fault("status", status, {"Location": other.url}))
        sup = boot(paths, fx, BOTH, clock=clock, refusal_limit=1)
        assert sup.submit(EVENT) == "escalated"
        assert sup.effect_status(KEY) == "blocked"
        assert sup.journal._get(KEY)["refusal_count"] == 0
        assert other.requests == [] and fx.count(KEY) == 0
        sup.close()
    finally:
        other.stop()


def test_consecutive_redirects_never_dead_letter(paths, clock, fx):
    """N redirects in a row stay blocked. Limit 1 would dead-letter a real refusal."""
    other = WebhookFixture()
    try:
        for status in (301, 302, 303):
            fx.faults.append(Fault("status", status, {"Location": other.url}))
        sup = boot(paths, fx, BOTH, clock=clock, refusal_limit=1)
        assert sup.submit(EVENT) == "escalated"
        for _ in range(2):
            row = sup.journal._get(KEY)
            assert row["status"] == "blocked" and row["refusal_count"] == 0
            assert sup.resolve_effect(KEY, "retry") == "retry:applied"
            assert f"{KEY}:blocked" in sup.recover()["reconciled_effects"]
        row = sup.journal._get(KEY)
        assert row["status"] == "blocked" and row["refusal_count"] == 0
        assert fx.count(KEY) == 0 and fx.posts() == 3
        assert other.requests == []
        sup.close()
    finally:
        other.stop()


@pytest.mark.parametrize("url, why", [
    ("http://localhost:8080/hooks", "localhost"),
    ("http://10.0.0.5/hooks", "requires https"),
    ("https://user:pw@example.com/hooks", "credentials"),
    ("ftp://127.0.0.1/hooks", "scheme"),
])
def test_endpoints_follow_the_inference_transport_rules(url, why):
    with pytest.raises(ValueError, match=why):
        WebhookClient(url)


# ---------------------------------------------------------------------- fencing and grants
def test_a_stale_owner_is_stopped_locally_and_at_the_receiver(paths, clock, fx):
    sup1 = boot(paths, fx, BOTH, clock=clock, owner="host-A", ttl=10)      # generation 1
    clock.advance(20)
    sup2 = boot(paths, fx, BOTH, clock=clock, owner="host-B", ttl=10)      # generation 2
    sup2.submit(EVENT)
    assert [d.fence for d in fx.deliveries] == [2]

    with pytest.raises(FencedError):
        sup1.submit(EVENT)                                   # the local fence: no request
    assert fx.posts() == 1
    # A stale owner that got past the local fence still cannot land: the receiver refuses.
    with pytest.raises(StaleFenceRejected):
        WebhookClient(fx.url).deliver(KEY, {"state": "stale"}, fence=sup1.generation)
    assert fx.count(KEY) == 1
    sup1.close()
    sup2.close()


def test_a_receiver_that_ignores_the_fence_cannot_stop_a_stale_owner(paths, clock, fx):
    """The other documented limit: local fencing guards local commits only. A receiver
    with no fence check and no deduplication applies a stale owner's request."""
    serve(fx, NEITHER)
    fx.enforce_fence = False
    sup = boot(paths, fx, NEITHER, clock=clock)
    sup.submit(EVENT)
    WebhookClient(fx.url).deliver(KEY, {"state": "stale"}, fence=0)
    assert fx.count(KEY) == 2
    sup.close()


def test_a_revoked_grant_sends_nothing_and_survives_restart(paths, clock, fx):
    sup1 = boot(paths, fx, BOTH, clock=clock)
    sup1.revoke("webhook", "webhook.deliver")
    assert sup1.submit(EVENT) == "escalated"
    assert sup1.effect_status(KEY) == "dead_letter"
    assert sup1.router.status(EVENT["event_id"]) == "dead"
    assert fx.requests == []
    sup1.close()

    # Restart must not raise, must not execute the dead letter, and must not drop it.
    sup2 = boot(paths, fx, BOTH, clock=clock, game=True)
    assert sup2.recover()["replayed_events"] == []
    assert fx.requests == [] and sup2.effect_status(KEY) == "dead_letter"
    assert sup2.router.status(EVENT["event_id"]) == "dead"
    assert not sup2.grants.effective("webhook", "webhook.deliver")
    assert sup2.submit(game_event()) == "acked"              # the rest of Stark recovered
    sup2.close()
