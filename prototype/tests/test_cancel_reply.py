"""Cancel reply: a user can cancel a pending or in-flight reply, and the runtime honors it.

Tests the full cancel path: surface command, journal cancel, commit refusal, and restart
recovery, with race conditions, stale presence fencing, and real subprocess SIGKILL.
"""

from __future__ import annotations

import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gameshark.gateway_client import GatewayClient, GatewayError
from gameshark.inference import (
    CallSpec,
    Capabilities,
    FakeProvider,
    Locality,
    OpenAICompatProvider,
    ProviderConfig,
    Script,
)
from gameshark.inference.tracker import LoadPlan, TrackerPolicy
from gameshark.stark_chat import CONVERSATION, call_id_for
from tests.file_transport import write
from tests.gateway_runtime import Runtime, short_dir
from tests.openai_fixture import OpenAIFixture, Reply, completion

ROOT = Path(__file__).resolve().parents[1]

QUICK = TrackerPolicy(plans=(LoadPlan("probe", probe_timeout_s=0.3),), cooldown_s=0.3)


# ---------------------------------------------------------------------- helpers
def runtime(tmp_path: Path, *, fake: bool = False, base: str | None = None,
            spec: CallSpec | None = None, lan: bool = False) -> Runtime:
    if fake:
        def providers():
            caps = Capabilities("test-model", Locality.LOCAL, 4096, max_concurrency=2)
            p = FakeProvider("test", capabilities=caps)
            p._scripts[call_id_for(1, 0)] = Script(delays=(2.0, 0.1, 0.1))
            return [ProviderConfig(p, fingerprint="test")]
    else:
        assert base is not None
        def providers():
            p = OpenAICompatProvider("local", f"{base}/v1", "m", 4096, max_concurrency=2,
                                     extra_body={"chat_template_kwargs": {"enable_thinking": False}},
                                     read_idle_s=5.0)
            return [ProviderConfig(p, fingerprint=p.config_fingerprint)]
    return Runtime(tmp_path / "runtime.db", short_dir(), providers=providers,
                   spec=spec, tracker_policy=QUICK, lan=lan).start()


def _connect(db: Path) -> sqlite3.Connection:
    return sqlite3.connect(db, timeout=5)


def rows(db: Path) -> list[tuple]:
    conn = _connect(db)
    try:
        return conn.execute("SELECT seq, role, content FROM messages WHERE conversation_id=? "
                            "ORDER BY seq", (CONVERSATION,)).fetchall()
    finally:
        conn.close()


def call_status(db: Path, call_id: str) -> str | None:
    conn = _connect(db)
    try:
        row = conn.execute("SELECT status FROM inference_calls WHERE call_id=?",
                           (call_id,)).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def gen(c) -> int:
    return c.call("snapshot")["presence"]["generation"]


def send(c, mid: str, text: str) -> dict:
    return c.call("send", conversation_id=CONVERSATION, client_msg_id=mid, text=text,
                  presence_gen=gen(c))


def cancel_reply(c, seq: int) -> dict:
    return c.call("cancel_reply", conversation_id=CONVERSATION, seq=seq, presence_gen=gen(c))


def retry_reply(c, seq: int) -> dict:
    return c.call("retry_reply", conversation_id=CONVERSATION, seq=seq, presence_gen=gen(c))


def reply_state(c) -> dict | None:
    return c.call("snapshot")["activity"].get("reply")


def wait_for(pred, timeout: float = 10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            if (v := pred()):
                return v
        except sqlite3.OperationalError:
            pass
        time.sleep(0.02)
    raise AssertionError("condition never held")


def pump_events(c, until, timeout: float = 10.0) -> None:
    """Read pushed frames into c.events until until(c) holds."""
    end = time.monotonic() + timeout
    while not until(c):
        if time.monotonic() > end:
            raise AssertionError("pushed state never arrived")
        c.call("ping")


# ---------------------------------------------------------------------- basic cancel
def test_cancel_queued_reply_before_it_starts(tmp_path):
    """A cancel before the call starts transitions it to cancelled durably."""
    rt = runtime(tmp_path, fake=True)
    try:
        with rt.client() as mac:
            send(mac, "m1", "count to 10")
            # The fake provider has a 2s delay, so we can cancel before it starts.
            time.sleep(0.1)
            result = cancel_reply(mac, 1)
            assert result["cancelled"] is True
            # Give it time to prove nothing commits after the cancel.
            time.sleep(2.5)
            assert call_status(rt.db, call_id_for(1, 0)) == "cancelled"
            assert [r[1] for r in rows(rt.db)] == ["system", "user"]  # no assistant row
    finally:
        rt.close()


def test_cancel_active_stream_refuses_late_result(tmp_path, fx: OpenAIFixture):
    """A cancel mid stream refuses the result when it finishes."""
    gate = threading.Event()
    def route(_body):
        gate.wait(10)
        return Reply(parts=[completion(["answer"])])
    fx.routes["/v1/chat/completions"] = route
    
    rt = runtime(tmp_path, base=fx.base)
    try:
        with rt.client() as mac:
            send(mac, "m1", "question")
            # Wait until the call is thinking (stream started).
            wait_for(lambda: reply_state(mac) is not None and 
                     reply_state(mac).get("state") == "thinking", timeout=5.0)
            # Cancel while it's streaming.
            result = cancel_reply(mac, 1)
            assert result["cancelled"] is True
            # Let the provider finish.
            gate.set()
            time.sleep(0.5)
            # The result was refused; no assistant row committed.
            assert call_status(rt.db, call_id_for(1, 0)) == "cancelled"
            assert [r[1] for r in rows(rt.db)] == ["system", "user"]
    finally:
        rt.close()


def test_cancel_vs_commit_race_has_exactly_one_winner(tmp_path, fx: OpenAIFixture):
    """When cancel and commit race, exactly one succeeds."""
    fx.routes["/v1/chat/completions"] = Reply(parts=[completion(["fast answer"])])
    
    rt = runtime(tmp_path, base=fx.base)
    try:
        with rt.client() as mac:
            send(mac, "m1", "fast question")
            # Race: cancel as soon as the state appears, while commit may be happening.
            wait_for(lambda: reply_state(mac) is not None, timeout=5.0)
            try:
                result = cancel_reply(mac, 1)
                cancelled = result["cancelled"]
            except GatewayError:
                # The commit won before the cancel could check.
                cancelled = False
            
            time.sleep(0.5)
            status = call_status(rt.db, call_id_for(1, 0))
            assistant_rows = [r for r in rows(rt.db) if r[1] == "assistant"]
            
            # Exactly one outcome: either cancelled with no row, or done with one row.
            if cancelled:
                assert status == "cancelled"
                assert len(assistant_rows) == 0
            else:
                assert status == "done"
                assert len(assistant_rows) == 1
                assert assistant_rows[0][2] == "fast answer"
    finally:
        rt.close()


def test_cannot_cancel_already_committed_reply(tmp_path, fx: OpenAIFixture):
    """A cancel after the reply committed returns False and leaves it alone."""
    fx.routes["/v1/chat/completions"] = Reply(parts=[completion(["answer"])])
    
    rt = runtime(tmp_path, base=fx.base)
    try:
        with rt.client() as mac:
            send(mac, "m1", "question")
            # Wait for the reply to finish.
            pump_events(mac, lambda c: reply_state(c) is None, timeout=5.0)
            assert call_status(rt.db, call_id_for(1, 0)) == "done"
            
            # Try to cancel the finished reply.
            with pytest.raises(GatewayError, match="is not unanswered"):
                cancel_reply(mac, 1)
            
            # The reply stays committed.
            assert call_status(rt.db, call_id_for(1, 0)) == "done"
            assert [r[1] for r in rows(rt.db)] == ["system", "user", "assistant"]
    finally:
        rt.close()


# ---------------------------------------------------------------------- presence fencing
def test_stale_presence_gen_refuses_cancel(tmp_path):
    """A cancel from a stale presence_gen is refused before any write."""
    rt = runtime(tmp_path, fake=True)
    try:
        with rt.client() as mac:
            g = gen(mac)
            send(mac, "m1", "count to 10")
            time.sleep(0.1)
            
            # Try to cancel with a stale (too low) generation.
            # The current generation is 1, so 0 is stale.
            with pytest.raises(GatewayError, match="stale_presence"):
                mac.call("cancel_reply", conversation_id=CONVERSATION, seq=1,
                        presence_gen=g - 1 if g > 1 else 0)
            
            # The call was not cancelled.
            assert call_status(rt.db, call_id_for(1, 0)) == "pending"
    finally:
        rt.close()


# ---------------------------------------------------------------------- real subprocess kills
# Same shape as tests/test_gateway_daemon.py: a real `stark.py run` process, SIGKILL from
# the parent, then a fresh process on the same database. Nothing here skips.
@pytest.fixture
def env(tmp_path):
    fixture = tmp_path / "github.json"
    write(fixture)
    sock_dir = short_dir()
    db = sock_dir / "runtime.db"
    e = {**os.environ, "GAMESHARK_TRANSPORT": "tests.file_transport:make",
         "GAMESHARK_FIXTURE": str(fixture), "PYTHONPATH": str(ROOT)}
    for var in ("GITHUB_TOKEN", "STARK_SOCKET", "STARK_TOKEN", "GAMESHARK_INFERENCE_URL",
                "GAMESHARK_INFERENCE_MODEL"):
        e.pop(var, None)
    return {"env": e, "db": db, "sock": sock_dir / "gateway" / "stark.sock",
            "token": sock_dir / "gateway" / "gateway.token"}


def daemon(env, delay: float = 0.2) -> subprocess.Popen:
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "stark.py"), "--db", str(env["db"]),
         "--interval", "0.5", "run", "--fake-model", "--fake-delay", str(delay)],
        env=env["env"], cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    lines: list[str] = []
    assert proc.stdout is not None
    for line in proc.stdout:
        lines.append(line)
        if "gateway listening" in line:
            return proc
    raise AssertionError("daemon exited before serving the gateway:\n" + "".join(lines))


def surface(env) -> GatewayClient:
    return GatewayClient(env["sock"], bytes.fromhex(env["token"].read_text()))


def stop(proc: subprocess.Popen, sig=signal.SIGTERM) -> int:
    proc.send_signal(sig)
    return proc.wait(timeout=20)


def ledger(db: Path, call_id: str) -> list[tuple]:
    conn = _connect(db)
    try:
        return conn.execute(
            "SELECT attempt, status FROM budget_ledger WHERE call_id=? ORDER BY attempt",
            (call_id,)).fetchall()
    finally:
        conn.close()


def assistant_count(db: Path) -> int:
    return sum(1 for r in rows(db) if r[1] == "assistant")


def test_cancel_survives_sigkill_before_provider_returns(env):
    """A cancel committed before the provider returns stays cancelled after SIGKILL."""
    call = call_id_for(1, 0)
    d1 = daemon(env, 30)
    try:
        with surface(env) as mac:
            send(mac, "m1", "count slowly")
            wait_for(lambda: call_status(env["db"], call) == "pending")
            assert cancel_reply(mac, 1)["cancelled"] is True
            assert assistant_count(env["db"]) == 0
        assert d1.poll() is None
        assert stop(d1, signal.SIGKILL) == -signal.SIGKILL
    finally:
        if d1.poll() is None:
            stop(d1, signal.SIGKILL)

    d2 = daemon(env, 0)
    try:
        # A live call would have answered by now. Replay must not.
        time.sleep(0.6)
        assert call_status(env["db"], call) == "cancelled"
        assert [r[1] for r in rows(env["db"])] == ["system", "user"]
        with surface(env) as mac:
            view = reply_state(mac)
            assert view is not None and view["state"] == "failed"
            assert view["error"] == "CallCancelled"
    finally:
        assert stop(d2) == 0


def test_cancel_after_sigkill_mid_provider_refuses_late_commit(env):
    """SIGKILL mid-call, then cancel, and the successor's result does not commit."""
    call = call_id_for(1, 0)
    d1 = daemon(env, 30)
    try:
        with surface(env) as mac:
            send(mac, "m1", "still thinking")
            wait_for(lambda: call_status(env["db"], call) == "pending")
            assert assistant_count(env["db"]) == 0
        assert d1.poll() is None
        assert stop(d1, signal.SIGKILL) == -signal.SIGKILL
    finally:
        if d1.poll() is None:
            stop(d1, signal.SIGKILL)

    # The successor reruns the same call_id. Cancel once that attempt is in flight, then
    # let the provider finish: commit must refuse the result.
    d2 = daemon(env, 5)
    try:
        wait_for(lambda: any(a == 2 and s == "reserved" for a, s in ledger(env["db"], call)))
        with surface(env) as mac:
            assert cancel_reply(mac, 1)["cancelled"] is True
        wait_for(lambda: any(a == 2 and s == "settled" for a, s in ledger(env["db"], call)),
                 timeout=15)
        assert call_status(env["db"], call) == "cancelled"
        assert assistant_count(env["db"]) == 0
        assert ledger(env["db"], call)[0] == (1, "lost")
    finally:
        assert stop(d2) == 0
        assert call_status(env["db"], call) == "cancelled"
        assert [r[1] for r in rows(env["db"])] == ["system", "user"]


def test_retry_after_cancel_starts_a_new_attempt(env):
    """After a cancelled reply survives SIGKILL, retry runs one new call and commits once."""
    original = call_id_for(1, 0)
    d1 = daemon(env, 30)
    try:
        with surface(env) as mac:
            send(mac, "m1", "try again later")
            wait_for(lambda: call_status(env["db"], original) == "pending")
            assert cancel_reply(mac, 1)["cancelled"] is True
        assert d1.poll() is None
        assert stop(d1, signal.SIGKILL) == -signal.SIGKILL
    finally:
        if d1.poll() is None:
            stop(d1, signal.SIGKILL)

    d2 = daemon(env, 0)
    try:
        with surface(env) as mac:
            view = reply_state(mac)
            assert view is not None and view["state"] == "failed"
            assert view["error"] == "CallCancelled"
            started = retry_reply(mac, 1)
            assert started == {"conversation_id": CONVERSATION, "seq": 1, "retry": 1,
                               "replayed": False}
            wait_for(lambda: assistant_count(env["db"]) == 1)
            again = retry_reply(mac, 1)
            assert again["retry"] == 1 and again["replayed"] is True
        time.sleep(0.4)
        assert assistant_count(env["db"]) == 1
        assert call_status(env["db"], original) == "cancelled"
        assert call_status(env["db"], call_id_for(1, 1)) == "done"
        text = next(r[2] for r in rows(env["db"]) if r[1] == "assistant")
        assert text.startswith("[fake model]")
    finally:
        assert stop(d2) == 0


@pytest.fixture
def fx():
    f = OpenAIFixture()
    yield f
    f.stop()
