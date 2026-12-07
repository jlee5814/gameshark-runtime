"""A revoked grant dead-letters the effect and its inbox event, and never sends.

The grant row is read in the same fenced transaction that writes dead_letter. A grant
restored before that read is dispatched. A grant restored after it stays dead until
the operator re-grants and resolves --retry. The SIGKILL tests are real subprocesses.
"""

from __future__ import annotations

import json
import signal
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gameshark.authz import GrantStore
from gameshark.clock import Clock
from gameshark.effects import Effect, ProbeResult
from gameshark.errors import CrashInjected, DeadLetterEffect, FencedError
from gameshark.lease import LeaseManager
from gameshark.store import connect
from sims.webhook import op_key, webhook_event
from tests.helpers import AGENT
from tests.test_effect_resolve import NOTE, release, stark
from tests.test_webhook_effect import BOTH, EVENT, KEY, boot
from tests.webhook_fixture import WebhookFixture


@pytest.fixture
def fx():
    server = WebhookFixture()
    yield server
    server.stop()


ROOT = Path(__file__).resolve().parents[1]
WORKER = Path(__file__).with_name("revoke_worker.py")


def _spawn(paths, fx, mode: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, str(WORKER), str(paths["runtime"]), fx.url, mode],
        check=False, capture_output=True, timeout=30,
    )


def _effect(conn, key: str):
    return conn.execute("SELECT * FROM effects WHERE key=?", (key,)).fetchone()


# ---------------------------------------------------------------------- revoke -> dead letter
def test_revoked_inbox_event_and_pending_effect_dead_letter(paths, fx):
    """No effect row yet, and a pending effect: both become dead_letter, and the
    receiver sees no request."""
    sup = boot(paths, fx, BOTH)
    sup.revoke("webhook", "webhook.deliver")
    assert sup.submit(EVENT) == "escalated"
    assert sup.effect_status(KEY) == "dead_letter"
    assert sup.journal._get(KEY)["refusal_count"] == 0
    assert sup.responsibility_state(KEY) == "blocked"
    assert sup.router.status(EVENT["event_id"]) == "dead"
    assert fx.requests == []
    release(sup)

    listed = stark(paths["runtime"], "list", "--blocked")
    assert listed.returncode == 0 and KEY in listed.stdout and "dead_letter" in listed.stdout

    sup = boot(paths, fx, BOTH)
    assert sup.effect_status(KEY) == "dead_letter" and fx.requests == []
    sup.grant("webhook", "webhook.deliver")
    other = webhook_event("build", "7")
    other_key = op_key("build", "7")
    release(sup)

    sup = boot(paths, fx, BOTH, crash_at={"B_after_intent"})
    with pytest.raises(CrashInjected):
        sup.submit(other)
    assert sup.effect_status(other_key) == "pending"
    assert sup.router.status(other["event_id"]) == "pending"
    sup.revoke("webhook", "webhook.deliver")
    release(sup)
    assert fx.requests == []

    sup = boot(paths, fx, BOTH)
    assert sup.effect_status(other_key) == "dead_letter"
    assert sup.router.status(other["event_id"]) == "dead"
    assert sup.responsibility_state(other_key) == "blocked"
    assert fx.requests == []
    # The first row stays dead. Restoring nothing, and recovery sends nothing.
    assert sup.effect_status(KEY) == "dead_letter"
    release(sup)


def test_a_revoked_row_is_never_dispatched(paths, fx):
    """Every recovery of a dead letter is zero calls, not a hidden probe."""
    sup = boot(paths, fx, BOTH)
    sup.revoke("webhook", "webhook.deliver")
    assert sup.submit(EVENT) == "escalated"
    release(sup)
    sup = boot(paths, fx, BOTH)
    assert sup.recover()["replayed_events"] == []
    assert sup.effect_status(KEY) == "dead_letter"
    release(sup)
    sup = boot(paths, fx, BOTH)
    assert fx.requests == [] and fx.posts() == 0 and fx.gets() == 0 and fx.count(KEY) == 0
    release(sup)


# ---------------------------------------------------------------------- operator choices
def test_a_revoked_emitter_cannot_borrow_another_adapters_grant(paths, fx):
    """The grant is the adapter that owns the emit, or the durable intent on recovery.
    An effect that names some other adapter still holding the capability sends nothing."""
    sup = boot(paths, fx, BOTH)
    sup.revoke("webhook", "webhook.deliver")
    sup.grant("other", "webhook.deliver")
    webhook = sup.registry.get("webhook")
    forged = Effect(
        key=KEY, intent={"adapter": "other", "topic": "build", "ref": "42", "body": {},
                         "responsibility_id": KEY, "closes_responsibility": True,
                         "inbox_event_id": EVENT["event_id"]},
        required_cap="webhook.deliver", adapter="other",
        do=lambda fence: webhook.client.deliver(KEY, {"state": "green"}, fence),
        probe=lambda: ProbeResult.absent(),
    )
    with pytest.raises(DeadLetterEffect):
        webhook.ctx.emit_effect(forged)
    assert fx.requests == []
    assert sup.effect_status(KEY) == "dead_letter"
    sup.grant("webhook", "webhook.deliver")
    release(sup)

    sup = boot(paths, fx, BOTH, crash_at={"B_after_intent"})
    pending = webhook_event("build", "8")
    pending_key = op_key("build", "8")
    with pytest.raises(CrashInjected):
        sup.submit(pending)
    assert sup.effect_status(pending_key) == "pending" and fx.requests == []
    sup.revoke("webhook", "webhook.deliver")
    sup.grant("other", "webhook.deliver")
    adapter = sup.registry.get("webhook")
    build = adapter.build_effect

    def lying(intent):
        eff = build(intent)
        eff.adapter = "other"
        eff.do = lambda fence: adapter.client.deliver(pending_key, {"state": "green"}, fence)
        eff.probe = lambda: ProbeResult.absent()
        return eff

    adapter.build_effect = lying
    assert sup._reconcile_pending_effects() == [f"{pending_key}:dead_letter"]
    assert fx.requests == []
    assert sup.effect_status(pending_key) == "dead_letter"
    release(sup)


def test_regrant_then_retry_dispatches_once(paths, fx):
    """--landed and --abandon send nothing. --retry while revoked dead-letters again.
    Re-grant, then --retry, lands once on a receiver that deduplicates."""
    sup = boot(paths, fx, BOTH)
    sup.revoke("webhook", "webhook.deliver")
    landed, abandoned, retry = (webhook_event("build", str(n)) for n in (1, 2, 3))
    keys = [op_key("build", str(n)) for n in (1, 2, 3)]
    for event in (landed, abandoned, retry):
        assert sup.submit(event) == "escalated"
    assert fx.requests == []
    release(sup)

    assert "landed:applied" in stark(
        paths["runtime"], "resolve", keys[0], "--landed", "--note", NOTE).stdout
    assert "abandon:applied" in stark(
        paths["runtime"], "resolve", keys[1], "--abandon", "--note", NOTE).stdout
    assert "retry:applied" in stark(
        paths["runtime"], "resolve", keys[2], "--retry", "--note", "again").stdout

    sup = boot(paths, fx, BOTH)
    assert sup.effect_status(keys[0]) == "done"
    assert sup.effect_status(keys[1]) == "abandoned"
    assert sup.effect_status(keys[2]) == "dead_letter"
    assert sup.router.status(landed["event_id"]) == "acked"
    assert sup.router.status(abandoned["event_id"]) == "dead"
    assert fx.requests == []
    release(sup)
    sup = boot(paths, fx, BOTH)
    assert fx.requests == []
    sup.grant("webhook", "webhook.deliver")
    release(sup)

    assert "retry:applied" in stark(
        paths["runtime"], "resolve", keys[2], "--retry", "--note", "send it").stdout
    sup = boot(paths, fx, BOTH)
    assert fx.count(keys[2]) == 1 and fx.posts() == 1
    assert fx.count(keys[0]) == 0 and fx.count(keys[1]) == 0
    assert sup.effect_status(keys[2]) == "done"
    assert sup.router.status(retry["event_id"]) == "acked"
    assert [d.key for d in fx.deliveries] == [keys[2]]
    release(sup)
    sup = boot(paths, fx, BOTH)
    assert fx.count(keys[2]) == 1 and fx.posts() == 1
    release(sup)


def test_restore_before_the_revocation_check_dispatches_once(paths, fx):
    """The in-memory cap set was built while the grant was revoked. A restore that
    commits before the check is what the transaction reads, so the effect is sent
    once. A restore that commits after the dead letter does not send."""
    sup = boot(paths, fx, BOTH)
    sup.revoke("webhook", "webhook.deliver")
    release(sup)
    sup = boot(paths, fx, BOTH)
    assert "webhook.deliver" not in sup.registry.get("webhook").ctx.caps
    other = connect(paths["runtime"])
    try:
        GrantStore(other, AGENT, sup.clock).grant("webhook", "webhook.deliver")
    finally:
        other.close()
    assert sup.submit(EVENT) == "acked"
    assert fx.count(KEY) == 1 and fx.posts() == 1
    assert sup.effect_status(KEY) == "done"
    release(sup)

    sup = boot(paths, fx, BOTH, crash_at={"B_after_intent"})
    pending = webhook_event("build", "9")
    pending_key = op_key("build", "9")
    with pytest.raises(CrashInjected):
        sup.submit(pending)
    release(sup)
    conn = connect(paths["runtime"])
    try:
        store = GrantStore(conn, AGENT, Clock())
        store.revoke("webhook", "webhook.deliver")
        store.grant("webhook", "webhook.deliver")
    finally:
        conn.close()
    sup = boot(paths, fx, BOTH)
    assert sup.effect_status(pending_key) == "done"
    assert fx.count(pending_key) == 1 and fx.posts() == 2
    release(sup)

    sup = boot(paths, fx, BOTH)
    sup.revoke("webhook", "webhook.deliver")
    late = webhook_event("build", "11")
    late_key = op_key("build", "11")
    assert sup.submit(late) == "escalated"
    assert sup.effect_status(late_key) == "dead_letter"
    assert fx.count(late_key) == 0 and fx.posts() == 2
    conn = connect(paths["runtime"])
    try:
        GrantStore(conn, AGENT, sup.clock).grant("webhook", "webhook.deliver")
    finally:
        conn.close()
    release(sup)
    sup = boot(paths, fx, BOTH)
    assert sup.effect_status(late_key) == "dead_letter"
    assert fx.count(late_key) == 0 and fx.posts() == 2
    release(sup)


def test_stale_generation_commits_nothing_for_a_revoked_effect(paths, fx, clock):
    sup1 = boot(paths, fx, BOTH, clock=clock, owner="host-A", ttl=10,
                crash_at={"B_after_intent"})
    with pytest.raises(CrashInjected):
        sup1.submit(EVENT)
    assert sup1.effect_status(KEY) == "pending" and fx.requests == []
    sup1.revoke("webhook", "webhook.deliver")
    clock.advance(20)
    conn = connect(paths["runtime"])
    try:
        gen = LeaseManager(conn, AGENT, clock).acquire("host-B", 30.0)
    finally:
        conn.close()
    assert gen == sup1.generation + 1
    intent = json.loads(sup1.journal._get(KEY)["intent"])
    eff = sup1.registry.get("webhook").build_effect(intent)
    with pytest.raises(FencedError):
        sup1.journal._dead_letter_if_revoked(eff, intent["adapter"])
    row = sup1.journal._get(KEY)
    assert row["status"] == "pending" and row["resolution"] is None
    assert sup1.router.status(EVENT["event_id"]) == "pending"
    assert fx.requests == []

    sup2 = boot(paths, fx, BOTH, clock=clock, owner="host-B", ttl=30)
    assert sup2.effect_status(KEY) == "dead_letter"
    assert sup2.router.status(EVENT["event_id"]) == "dead"
    assert fx.requests == []
    with pytest.raises(FencedError):
        sup1.resolve_effect(KEY, "retry", note="stale owner")
    row = sup2.journal._get(KEY)
    assert row["status"] == "dead_letter" and row["resolution"] is None
    assert row["resolved_by"] is None and row["resolved_at"] is None
    assert fx.requests == []
    sup1.close()
    sup2.close()


# ---------------------------------------------------------------------- real SIGKILL
def test_sigkill_between_revoke_detection_and_commit(paths, fx):
    sup = boot(paths, fx, BOTH, crash_at={"B_after_intent"})
    with pytest.raises(CrashInjected):
        sup.submit(EVENT)
    assert sup.effect_status(KEY) == "pending"
    assert sup.router.status(EVENT["event_id"]) == "pending"
    sup.revoke("webhook", "webhook.deliver")
    release(sup)
    assert fx.requests == []

    proc = _spawn(paths, fx, "detect")
    assert proc.returncode == -signal.SIGKILL, proc.stderr.decode()
    assert fx.requests == []
    conn = connect(paths["runtime"])
    try:
        assert _effect(conn, KEY)["status"] == "pending"
        event = conn.execute(
            "SELECT status FROM events WHERE event_id=?", (EVENT["event_id"],)
        ).fetchone()
        assert event["status"] == "pending"
    finally:
        conn.close()

    sup = boot(paths, fx, BOTH)
    assert sup.effect_status(KEY) == "dead_letter"
    assert sup.router.status(EVENT["event_id"]) == "dead"
    assert fx.requests == []
    release(sup)


def test_sigkill_after_regrant_and_retry_dispatches_once(paths, fx):
    sup = boot(paths, fx, BOTH)
    sup.revoke("webhook", "webhook.deliver")
    assert sup.submit(EVENT) == "escalated"
    assert sup.effect_status(KEY) == "dead_letter"
    release(sup)
    assert fx.requests == []

    proc = _spawn(paths, fx, "retry")
    assert proc.returncode == -signal.SIGKILL, proc.stderr.decode()
    assert fx.requests == []
    conn = connect(paths["runtime"])
    try:
        row = _effect(conn, KEY)
        assert row["status"] == "pending" and row["resolution"] == "retry"
        assert GrantStore(conn, AGENT, Clock()).effective("webhook", "webhook.deliver")
    finally:
        conn.close()

    sup = boot(paths, fx, BOTH)
    assert fx.count(KEY) == 1 and fx.posts() == 1
    assert sup.effect_status(KEY) == "done"
    assert sup.router.status(EVENT["event_id"]) == "acked"
    release(sup)
    sup = boot(paths, fx, BOTH)
    assert fx.count(KEY) == 1 and fx.posts() == 1
    release(sup)
