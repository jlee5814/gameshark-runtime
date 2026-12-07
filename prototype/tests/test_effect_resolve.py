"""Operator resolution of a blocked or dead-lettered effect, and the refusal limit.

Resolves go through `stark effects`, the same control path an operator uses. The
SIGKILL tests are real subprocesses: a kill inside the resolution transaction leaves
the old row, a kill after the commit leaves the new row, and neither row is a mix of
the two. `--landed` and `--abandon` send nothing. `--retry` only arms the row; the
next owner dispatches it once, under the same operation key, against a deduping receiver.
"""

from __future__ import annotations

import json
import signal
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gameshark.errors import CrashInjected, FencedError
from gameshark.store import connect
from sims.webhook import op_key, webhook_event
from stark import owner_token
from tests.helpers import AGENT, HOST, game_event, game_op, game_remote
from tests.test_webhook_effect import BOTH, EVENT, KEY, boot, redeliver
from tests.webhook_fixture import Fault, WebhookFixture


@pytest.fixture
def fx():
    server = WebhookFixture()
    yield server
    server.stop()

ROOT = Path(__file__).resolve().parents[1]
WORKER = Path(__file__).with_name("resolve_worker.py")
NOTE = "checked the delivery by hand"


def stark(db, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(ROOT / "stark.py"), "--db", str(db), "effects", *args],
        cwd=ROOT, capture_output=True, text=True, timeout=60, check=False,
    )


def release(sup) -> None:
    sup.stop()
    sup.close()


def block(paths, fx) -> None:
    """One ambiguous lookup: nothing was sent, and the effect is blocked."""
    fx.lookup_faults.append(Fault("status", 400))
    sup = boot(paths, fx, BOTH)
    assert sup.submit(EVENT) == "escalated"
    assert sup.effect_status(KEY) == "blocked"
    assert fx.posts() == 0 and fx.count(KEY) == 0
    release(sup)


# ---------------------------------------------------------------------- resolve choices
def test_resolve_landed_acks_without_an_external_call(paths, fx):
    block(paths, fx)
    listed = stark(paths["runtime"], "list", "--blocked")
    assert listed.returncode == 0 and KEY in listed.stdout and "blocked" in listed.stdout

    first = stark(paths["runtime"], "resolve", KEY, "--landed", "--note", NOTE)
    assert first.returncode == 0 and "landed:applied" in first.stdout
    sup = boot(paths, fx, BOTH)
    row = sup.journal._get(KEY)
    assert row["status"] == "done" and row["resolution"] == "landed"
    assert row["resolved_by"] == owner_token() and row["resolution_note"] == NOTE
    assert row["resolved_at"] is not None
    assert sup.responsibility_state(KEY) == "done"
    assert sup.router.status(EVENT["event_id"]) == "acked"
    assert fx.posts() == 0 and fx.count(KEY) == 0
    stamped = row["resolved_at"]
    release(sup)

    again = stark(paths["runtime"], "resolve", KEY, "--landed", "--note", "a different note")
    assert again.returncode == 0 and "landed:noop" in again.stdout
    sup = boot(paths, fx, BOTH)
    row = sup.journal._get(KEY)
    assert row["resolved_at"] == stamped and row["resolution_note"] == NOTE
    assert fx.posts() == 0
    release(sup)

    empty = stark(paths["runtime"], "list", "--blocked")
    assert empty.returncode == 0 and empty.stdout.strip() == "no blocked effects"


def test_resolve_abandon_is_terminal_and_never_dispatches(paths, fx):
    block(paths, fx)
    out = stark(paths["runtime"], "resolve", KEY, "--abandon", "--note", NOTE)
    assert out.returncode == 0 and "abandon:applied" in out.stdout
    sup = boot(paths, fx, BOTH)
    row = sup.journal._get(KEY)
    assert row["status"] == "abandoned" and row["resolution"] == "abandon"
    assert row["resolved_by"] == owner_token() and row["resolution_note"] == NOTE
    assert sup.responsibility_state(KEY) == "done"
    assert sup.responsibilities.get(KEY).checkpoint == "abandoned"
    assert sup.router.status(EVENT["event_id"]) == "dead"
    assert fx.posts() == 0 and fx.count(KEY) == 0
    # The same event is already terminal. Replaying it must not send.
    assert sup.submit(EVENT) == "escalated"
    assert fx.posts() == 0
    release(sup)
    sup = boot(paths, fx, BOTH)
    assert sup.effect_status(KEY) == "abandoned" and fx.posts() == 0
    release(sup)


def test_resolve_retry_of_a_dead_letter_dispatches_once(paths, fx):
    """Three countable refusals dead-letter the effect. --retry arms the same key, and
    the next owner delivers it once to a receiver that deduplicates."""
    for _ in range(3):
        fx.faults.append(Fault("status", 400))
    sup = boot(paths, fx, BOTH, refusal_limit=3)
    assert sup.submit(EVENT) == "deferred"
    assert redeliver(sup) == ["deferred"]
    assert redeliver(sup) == ["escalated"]
    assert sup.effect_status(KEY) == "dead_letter"
    assert sup.journal._get(KEY)["refusal_count"] == 3
    assert fx.count(KEY) == 0 and fx.posts() == 3
    assert sup.responsibility_state(KEY) == "blocked"
    release(sup)

    listed = stark(paths["runtime"], "list")
    assert listed.returncode == 0 and "dead_letter" in listed.stdout
    blocked = stark(paths["runtime"], "list", "--blocked")
    assert KEY in blocked.stdout and "dead_letter" in blocked.stdout

    out = stark(paths["runtime"], "resolve", KEY, "--retry", "--note", "send it")
    assert out.returncode == 0 and "retry:applied" in out.stdout
    again = stark(paths["runtime"], "resolve", KEY, "--retry", "--note", "send it")
    assert again.returncode == 0 and "retry:noop" in again.stdout
    clash = stark(paths["runtime"], "resolve", KEY, "--landed")
    assert clash.returncode == 1

    sup = boot(paths, fx, BOTH)
    assert fx.count(KEY) == 1 and fx.posts() == 4
    assert sup.effect_status(KEY) == "done"
    assert sup.responsibility_state(KEY) == "done"
    assert sup.router.status(EVENT["event_id"]) == "acked"
    release(sup)
    sup = boot(paths, fx, BOTH)
    assert fx.count(KEY) == 1 and fx.posts() == 4
    release(sup)


def test_resolve_of_a_non_blocked_effect_is_refused(paths, fx):
    sup = boot(paths, fx, BOTH)
    assert sup.submit(EVENT) == "acked"
    assert sup.effect_status(KEY) == "done"
    release(sup)
    out = stark(paths["runtime"], "resolve", KEY, "--landed", "--note", NOTE)
    assert out.returncode == 1
    sup = boot(paths, fx, BOTH)
    row = sup.journal._get(KEY)
    assert row["status"] == "done" and row["resolution"] is None
    assert row["resolved_by"] is None and fx.count(KEY) == 1
    release(sup)

    # Pending, after the intent and before any send, is not an operator decision either.
    # Read it back without a webhook owner: that owner would dispatch the pending row.
    other = webhook_event("build", "7")
    other_key = op_key("build", "7")
    sup = boot(paths, fx, BOTH, crash_at={"B_after_intent"})
    with pytest.raises(CrashInjected):
        sup.submit(other)
    assert sup.effect_status(other_key) == "pending"
    release(sup)
    assert fx.count(other_key) == 0
    refused = stark(paths["runtime"], "resolve", other_key, "--retry")
    assert refused.returncode == 1
    assert fx.count(other_key) == 0
    conn = connect(paths["runtime"])
    row = conn.execute(
        "SELECT status, resolution FROM effects WHERE key=?", (other_key,)
    ).fetchone()
    conn.close()
    assert row["status"] == "pending" and row["resolution"] is None


def test_stale_generation_resolve_commits_nothing(paths, fx, clock):
    fx.lookup_faults.append(Fault("status", 400))
    sup1 = boot(paths, fx, BOTH, clock=clock, owner="host-A", ttl=10)
    assert sup1.submit(EVENT) == "escalated"
    assert sup1.effect_status(KEY) == "blocked"
    clock.advance(20)
    sup2 = boot(paths, fx, BOTH, clock=clock, owner="host-B", ttl=10)
    assert sup2.generation == sup1.generation + 1
    with pytest.raises(FencedError):
        sup1.resolve_effect(KEY, "landed", note="stale owner")
    row = sup2.journal._get(KEY)
    assert row["status"] == "blocked" and row["resolution"] is None
    assert row["resolved_by"] is None and row["resolved_at"] is None
    assert row["resolution_note"] is None
    assert fx.posts() == 0 and fx.count(KEY) == 0
    sup1.close()
    sup2.close()


# ---------------------------------------------------------------------- dead letter
def test_dead_letter_after_n_consecutive_refusals(paths, fx):
    """A 400 counts. A 503 is transient and resets the streak. N is then counted again."""
    fx.faults.extend([
        Fault("status", 400), Fault("status", 503), Fault("status", 400), Fault("status", 400),
    ])
    sup = boot(paths, fx, BOTH, refusal_limit=2)
    assert sup.submit(EVENT) == "deferred"
    assert sup.journal._get(KEY)["refusal_count"] == 1
    assert redeliver(sup) == ["deferred"]                    # 503 resets the streak
    assert sup.effect_status(KEY) == "pending"
    assert sup.journal._get(KEY)["refusal_count"] == 0
    assert redeliver(sup) == ["deferred"]                    # 400, count 1
    assert sup.journal._get(KEY)["refusal_count"] == 1
    assert redeliver(sup) == ["escalated"]                   # 400, count 2, dead letter
    assert sup.effect_status(KEY) == "dead_letter"
    assert sup.journal._get(KEY)["refusal_count"] == 2
    assert fx.count(KEY) == 0 and fx.posts() == 4
    assert redeliver(sup) == []                              # not retried again
    assert fx.posts() == 4
    release(sup)


def test_definitive_refusal_dead_letters_on_the_first_rejection(paths, fx):
    fx.faults.append(Fault("status", 403))
    sup = boot(paths, fx, BOTH, refusal_limit=5)
    assert sup.submit(EVENT) == "escalated"
    assert sup.effect_status(KEY) == "dead_letter"
    assert sup.journal._get(KEY)["refusal_count"] == 1
    assert fx.count(KEY) == 0 and fx.posts() == 1
    assert sup.responsibility_state(KEY) == "blocked"
    release(sup)


def test_ambiguous_outcome_blocks_rather_than_dead_letters(paths, fx):
    """A lookup the receiver will not answer is UNKNOWN. Even with a limit of one, where
    a single refusal would dead-letter, the runtime blocks and does not guess."""
    fx.lookup_faults.append(Fault("status", 400))
    sup = boot(paths, fx, BOTH, refusal_limit=1)
    assert sup.submit(EVENT) == "escalated"
    assert sup.effect_status(KEY) == "blocked"
    assert sup.journal._get(KEY)["refusal_count"] == 0
    assert fx.posts() == 0 and fx.count(KEY) == 0
    release(sup)


# ---------------------------------------------------------------------- real SIGKILL
def _spawn(paths, fx, choice: str, label: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, str(WORKER), str(paths["runtime"]), fx.url, choice, label],
        check=False, capture_output=True, timeout=30,
    )


@pytest.mark.parametrize("choice,label,expect", [
    ("landed", "R_mid_resolve", "old"),
    ("abandon", "R_mid_resolve", "old"),
    ("landed", "R_after_resolve", "new"),
    ("abandon", "R_after_resolve", "new"),
])
def test_sigkill_during_resolve_keeps_old_or_new_and_sends_nothing(paths, fx, choice, label,
                                                                   expect):
    """Each kill point is one legal snapshot. A split row (a new status with no resolution,
    or a resolution left on the blocked row) is a failed commit and fails this test."""
    block(paths, fx)
    proc = _spawn(paths, fx, choice, label)
    assert proc.returncode == -signal.SIGKILL, proc.stderr.decode()
    assert fx.posts() == 0 and fx.count(KEY) == 0

    sup = boot(paths, fx, BOTH)
    row = sup.journal._get(KEY)
    if expect == "old":
        assert row["status"] == "blocked" and row["resolution"] is None
        assert row["resolved_by"] is None and row["resolved_at"] is None
        assert row["resolution_note"] is None
        assert sup.responsibility_state(KEY) == "blocked"
    else:
        assert row["resolution"] == choice and row["resolved_by"] == HOST
        assert row["resolved_at"] is not None and row["resolution_note"] == "operator checked"
        assert row["status"] == ("done" if choice == "landed" else "abandoned")
        assert sup.responsibility_state(KEY) == "done"
    assert fx.posts() == 0 and fx.count(KEY) == 0
    release(sup)


def _legacy_intent(db, key: str) -> None:
    """Drop the fields an effect journaled before this change did not store."""
    conn = connect(db)
    row = conn.execute("SELECT intent FROM effects WHERE key=?", (key,)).fetchone()
    intent = json.loads(row["intent"])
    intent.pop("closes_responsibility", None)
    intent.pop("inbox_event_id", None)
    conn.execute("UPDATE effects SET intent=? WHERE key=?", (json.dumps(intent), key))
    conn.commit()
    conn.close()


def test_a_legacy_blocked_effect_still_clears_its_escalation(paths, fx):
    """An upgraded database has the old intent: no duty flag and no inbox id."""
    block(paths, fx)
    _legacy_intent(paths["runtime"], KEY)
    out = stark(paths["runtime"], "resolve", KEY, "--landed", "--note", NOTE)
    assert out.returncode == 0 and "landed:applied" in out.stdout
    sup = boot(paths, fx, BOTH)
    assert sup.effect_status(KEY) == "done"
    assert sup.responsibility_state(KEY) == "done"
    assert sup.router.status(EVENT["event_id"]) == "acked"
    assert fx.posts() == 0 and fx.count(KEY) == 0
    release(sup)


def test_a_legacy_retry_still_closes_the_duty_when_it_lands(paths, fx):
    block(paths, fx)
    _legacy_intent(paths["runtime"], KEY)
    out = stark(paths["runtime"], "resolve", KEY, "--retry", "--note", "send it")
    assert out.returncode == 0 and "retry:applied" in out.stdout
    sup = boot(paths, fx, BOTH)
    assert fx.count(KEY) == 1 and fx.posts() == 1
    assert sup.effect_status(KEY) == "done"
    assert sup.responsibility_state(KEY) == "done"
    assert sup.router.status(EVENT["event_id"]) == "acked"
    release(sup)


def test_retry_after_a_revoked_grant_does_not_dispatch(paths, fx):
    """--retry arms the row. Recovery reads the grant, dead-letters it, and does not send."""
    block(paths, fx)
    sent = (fx.posts(), fx.gets(), fx.count(KEY))
    sup = boot(paths, fx, BOTH)
    sup.revoke("webhook", "webhook.deliver")
    release(sup)
    out = stark(paths["runtime"], "resolve", KEY, "--retry", "--note", "again")
    assert out.returncode == 0 and "retry:applied" in out.stdout
    sup = boot(paths, fx, BOTH)
    assert sup.effect_status(KEY) == "dead_letter"
    assert (fx.posts(), fx.gets(), fx.count(KEY)) == sent
    assert sup.router.status(EVENT["event_id"]) == "dead"
    release(sup)
    sup = boot(paths, fx, BOTH)
    assert sup.effect_status(KEY) == "dead_letter"
    assert (fx.posts(), fx.gets(), fx.count(KEY)) == sent
    release(sup)


def test_resolving_a_legacy_recurring_duty_does_not_end_it(paths, fx):
    """A standing duty blocked on one old effect goes back to active. It is not closed."""
    sup = boot(paths, fx, BOTH, game=True)
    assert sup.submit(game_event()) == "acked"
    assert sup.responsibility_state("game:m1") == "active"
    release(sup)
    key = game_op(turn=2)
    event = game_event(turn=2)
    intent = {"adapter": "game", "match": "m1", "turn": 2, "responsibility_id": "game:m1"}
    conn = connect(paths["runtime"])
    conn.execute(
        "INSERT INTO effects(key, agent_id, generation, status, external_id, intent, "
        "created, updated) VALUES(?,?,?,?,?,?,?,?)",
        (key, AGENT, 1, "blocked", None, json.dumps(intent), 1.0, 1.0),
    )
    conn.execute(
        "INSERT INTO events(event_id, adapter, type, payload, status, delivered_count, "
        "created) VALUES(?,?,?,?, 'dead', 1, ?)",
        (event["event_id"], "game", "turn", json.dumps(event["payload"]), 1.0),
    )
    conn.execute(
        "UPDATE responsibilities SET state='blocked', checkpoint='ambiguous' WHERE id=?",
        ("game:m1",),
    )
    conn.commit()
    conn.close()
    out = stark(paths["runtime"], "resolve", key, "--landed", "--note", NOTE)
    assert out.returncode == 0 and "landed:applied" in out.stdout
    sup = boot(paths, fx, BOTH, game=True)
    assert sup.effect_status(key) == "done"
    assert sup.responsibility_state("game:m1") == "active"
    assert sup.router.status(event["event_id"]) == "acked"
    assert game_remote(paths).move_count(key) == 0
    release(sup)


def test_sigkill_after_retry_dispatches_exactly_once(paths, fx):
    block(paths, fx)
    proc = _spawn(paths, fx, "retry", "R_after_resolve")
    assert proc.returncode == -signal.SIGKILL, proc.stderr.decode()
    assert fx.posts() == 0 and fx.count(KEY) == 0          # armed, not sent

    sup = boot(paths, fx, BOTH)
    assert fx.count(KEY) == 1 and fx.posts() == 1
    assert sup.effect_status(KEY) == "done"
    assert sup.responsibility_state(KEY) == "done"
    assert sup.router.status(EVENT["event_id"]) == "acked"
    release(sup)
    sup = boot(paths, fx, BOTH)
    assert fx.count(KEY) == 1 and fx.posts() == 1
    release(sup)
