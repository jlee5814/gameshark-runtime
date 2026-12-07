"""`stark doctor`: a preflight that observes and never repairs.

It must report a host that is not set up without creating anything, read a live database
without changing a byte of it, probe only the endpoint the operator named, and never
print a secret.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import stark
from gameshark import doctor
from gameshark.gateway import load_or_create_token
from gameshark.store import connect, write_txn
from gameshark.supervisor import AgentSupervisor
from gameshark.worker import InstanceLock
from tests.gateway_runtime import Runtime, short_dir
from tests.helpers import AGENT, HOST
from tests.openai_fixture import OpenAIFixture, refused_port

SECRET = "ghp_doctor_must_never_print_this"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ("GAMESHARK_INFERENCE_URL", "GAMESHARK_INFERENCE_MODEL", "STARK_SOCKET",
                 "STARK_TOKEN", "GAMESHARK_DB"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITHUB_TOKEN", SECRET)


def run(capsys, *argv: str) -> tuple[int, str]:
    code = stark.main(list(argv))
    return code, capsys.readouterr().out


def report(capsys, *argv: str) -> tuple[int, dict[str, dict]]:
    code, out = run(capsys, *argv, "--json")
    data = json.loads(out)
    assert data["ok"] == (code == 0)
    return code, {c["name"]: c for c in data["checks"]}


def tree(root: Path) -> dict[str, str]:
    """Every file under root with a digest of its bytes."""
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file()}


def started_db(tmp_path: Path) -> Path:
    db = tmp_path / "state" / "runtime.db"
    db.parent.mkdir()
    sup = AgentSupervisor(db_path=db, agent_id=AGENT, owner_token=HOST)
    sup.start()
    sup.close()
    return db


# ---------------------------------------------------------------------- a host not set up
def test_a_host_with_no_state_passes_and_nothing_is_created(tmp_path, capsys):
    db = tmp_path / "never" / "made" / "runtime.db"
    code, checks = report(capsys, "--db", str(db), "doctor", "--offline")
    assert code == 0
    assert checks["database"]["status"] == "ok"
    assert "not created yet" in checks["database"]["detail"]
    assert checks["daemon"]["detail"] == "not running"
    assert "not created yet" in checks["gateway"]["detail"]
    assert list(tmp_path.iterdir()) == []          # not the directory, the db, or a lock


def test_a_database_that_cannot_be_created_fails(tmp_path, capsys):
    locked = tmp_path / "locked"
    locked.mkdir(mode=0o500)
    if os.access(locked, os.W_OK):
        pytest.skip("this user writes through directory modes (root)")
    code, checks = report(capsys, "--db", str(locked / "runtime.db"), "doctor", "--offline")
    assert code == 1 and checks["database"]["status"] == "fail"


# ---------------------------------------------------------------------- a live database
def test_it_reads_identity_lease_and_work_without_changing_a_byte(tmp_path, capsys):
    db = started_db(tmp_path)
    conn = connect(db)
    uuid = conn.execute("SELECT uuid FROM identity").fetchone()["uuid"]
    conn.close()
    before = tree(tmp_path)

    code, checks = report(capsys, "--db", str(db), "doctor", "--offline")

    assert code == 0
    assert checks["identity"]["detail"] == uuid
    assert checks["lease"]["detail"].startswith(f"generation 1 held by {HOST}")
    assert checks["responsibilities"]["status"] == "ok"
    assert checks["effects"]["status"] == "ok"
    assert checks["inbox"]["detail"] == "0 pending events"

    after = tree(tmp_path)
    assert after.pop("state/runtime.db") == before["state/runtime.db"]   # not one byte
    # SQLite's own sidecars for a read of a WAL database: an empty log and its index.
    # No lock file, no gateway directory, no token.
    assert set(after) <= {"state/runtime.db-wal", "state/runtime.db-shm"}
    assert (tmp_path / "state" / "runtime.db-wal").stat().st_size == 0


def test_an_expired_lease_reads_as_free(tmp_path):
    db = started_db(tmp_path)
    lease = {c.name: c for c in doctor.check_database(db, AGENT, now=time.time() + 3600)}
    assert lease["lease"].detail == "generation 1 free"


def test_blocked_work_is_a_warning_that_names_it(tmp_path, capsys):
    db = started_db(tmp_path)
    conn = connect(db)
    with write_txn(conn):
        conn.execute("INSERT INTO responsibilities(id, agent_id, kind, state, payload, "
                     "created, updated) VALUES('monitor:a/b:1', ?, 'monitor', 'blocked', "
                     "'{}', 0, 0)", (AGENT,))
        conn.execute("INSERT INTO effects(key, agent_id, generation, status, intent, "
                     "created, updated) VALUES('op-1', ?, 1, 'blocked', '{}', 0, 0)",
                     (AGENT,))
    conn.close()
    code, checks = report(capsys, "--db", str(db), "doctor", "--offline")
    assert code == 0                               # Stark still runs; the operator decides
    assert checks["responsibilities"]["status"] == "warn"
    assert "monitor:a/b:1" in checks["responsibilities"]["detail"]
    assert checks["effects"]["status"] == "warn"
    assert "never retried" in checks["effects"]["detail"]


def test_a_file_that_is_not_a_runtime_database_fails(tmp_path, capsys):
    junk = tmp_path / "runtime.db"
    junk.write_bytes(b"this is not sqlite" * 64)
    code, checks = report(capsys, "--db", str(junk), "doctor", "--offline")
    assert code == 1 and checks["database"]["status"] == "fail"
    assert junk.read_bytes() == b"this is not sqlite" * 64


def test_a_held_instance_lock_reads_as_a_running_daemon(tmp_path, capsys):
    db = started_db(tmp_path)
    assert not doctor.daemon_running(db)
    assert not Path(f"{db}.lock").exists()         # asking created no lock file
    with InstanceLock(db):
        assert doctor.daemon_running(db)
        _, checks = report(capsys, "--db", str(db), "doctor", "--offline")
        assert checks["daemon"]["detail"] == "running"
    assert not doctor.daemon_running(db)


# ---------------------------------------------------------------------- credentials
def test_the_token_is_reported_by_source_and_never_printed(tmp_path, capsys):
    for extra in ((), ("--json",)):
        code, out = run(capsys, "--db", str(tmp_path / "runtime.db"), "doctor",
                        "--offline", *extra)
        assert code == 0
        assert "from GITHUB_TOKEN" in out and SECRET not in out


def test_a_gh_login_token_warns_about_its_scope_and_stays_out_of_the_output():
    def gh(*_a, **_k):
        return subprocess.CompletedProcess([], 0, stdout=SECRET + "\n", stderr="")

    c = doctor.check_github_token(env={}, which=lambda _n: "/usr/bin/gh", run=gh)
    assert c.status == "warn" and "write scope" in c.detail and SECRET not in c.detail


def test_no_token_anywhere_is_a_warning():
    c = doctor.check_github_token(env={}, which=lambda _n: None)
    assert c.status == "warn" and "GITHUB_TOKEN" in c.detail


# ---------------------------------------------------------------------- inference
@pytest.fixture
def fx():
    f = OpenAIFixture(model="qwen")
    yield f
    f.stop()


def test_a_served_model_passes_with_exactly_one_get(tmp_path, capsys, fx):
    code, checks = report(capsys, "--db", str(tmp_path / "runtime.db"), "doctor",
                          "--inference-url", f"{fx.base}/v1", "--model", "qwen")
    assert code == 0 and checks["inference"]["status"] == "ok"
    assert "(local)" in checks["inference"]["detail"]
    assert [(m, p) for m, p, _, _ in fx.log] == [("GET", "/v1/models")]


def test_an_unlisted_model_warns_and_a_dead_endpoint_fails(tmp_path, capsys, fx):
    db = str(tmp_path / "runtime.db")
    code, checks = report(capsys, "--db", db, "doctor", "--inference-url", f"{fx.base}/v1",
                          "--model", "another")
    assert code == 0 and checks["inference"]["status"] == "warn"
    dead = f"http://127.0.0.1:{refused_port()}/v1"
    code, checks = report(capsys, "--db", db, "doctor", "--inference-url", dead)
    assert code == 1 and checks["inference"]["status"] == "fail"


def test_an_endpoint_run_would_refuse_fails_before_any_request(tmp_path, capsys, fx):
    url = f"http://localhost:{fx.port}/v1"         # a hostname is never trusted as local
    code, checks = report(capsys, "--db", str(tmp_path / "runtime.db"), "doctor",
                          "--inference-url", url)
    assert code == 1 and "refused" in checks["inference"]["detail"]
    assert fx.log == []


def test_offline_sends_nothing(tmp_path, capsys, fx):
    code, checks = report(capsys, "--db", str(tmp_path / "runtime.db"), "doctor",
                          "--inference-url", f"{fx.base}/v1", "--offline")
    assert code == 0 and checks["inference"]["status"] == "skip"
    assert fx.log == []


def test_the_endpoint_comes_from_the_environment_like_run(tmp_path, capsys, fx, monkeypatch):
    monkeypatch.setenv("GAMESHARK_INFERENCE_URL", f"{fx.base}/v1")
    monkeypatch.setenv("GAMESHARK_INFERENCE_MODEL", "qwen")
    _, checks = report(capsys, "--db", str(tmp_path / "runtime.db"), "doctor")
    assert checks["inference"]["status"] == "ok"


# ---------------------------------------------------------------------- gateway
def test_a_token_others_can_read_fails(tmp_path, capsys):
    db = started_db(tmp_path)
    gw = db.parent / "gateway"
    load_or_create_token(gw / "gateway.token")
    _, checks = report(capsys, "--db", str(db), "doctor", "--offline")
    assert checks["gateway"]["status"] == "ok" and "private" in checks["gateway"]["detail"]
    (gw / "gateway.token").chmod(0o644)
    code, checks = report(capsys, "--db", str(db), "doctor", "--offline")
    assert code == 1 and checks["gateway"]["status"] == "fail"
    assert "mode 644" in checks["gateway"]["detail"]


def test_a_serving_gateway_answers_the_ping(tmp_path, capsys):
    sock_dir = short_dir()
    rt = Runtime(tmp_path / "runtime.db", sock_dir).start()
    try:
        with InstanceLock(rt.db):                  # the in process runtime takes no lock
            code, checks = report(capsys, "--db", str(rt.db), "doctor", "--socket",
                                  str(rt.sock), "--token", str(rt.token_path))
            assert code == 0 and checks["gateway"]["detail"] == f"{rt.sock} answers"
            _, checks = report(capsys, "--db", str(rt.db), "doctor", "--offline",
                               "--socket", str(rt.sock), "--token", str(rt.token_path))
            assert checks["gateway"]["status"] == "skip"
    finally:
        rt.close()


def test_a_daemon_that_serves_no_socket_here_fails_the_ping(tmp_path, capsys):
    db = started_db(tmp_path)
    load_or_create_token(db.parent / "gateway" / "gateway.token")
    with InstanceLock(db):
        code, checks = report(capsys, "--db", str(db), "doctor")
    assert code == 1 and checks["gateway"]["status"] == "fail"
    assert "does not answer" in checks["gateway"]["detail"]


# ---------------------------------------------------------------------- the entry point
def test_the_installed_stark_command_is_the_same_cli(tmp_path):
    entry = Path(sys.executable).with_name("stark")
    if not entry.exists():
        pytest.skip("project not installed in this environment (uv sync installs it)")
    out = subprocess.run([str(entry), "--db", str(tmp_path / "runtime.db"), "doctor",
                          "--offline", "--json"], capture_output=True, text=True, timeout=60,
                         check=False)
    assert out.returncode == 0, out.stderr
    assert {c["name"] for c in json.loads(out.stdout)["checks"]} >= {"python", "database"}
    assert list(tmp_path.iterdir()) == []


def test_an_editable_install_runs_the_file_being_edited(tmp_path):
    """The install must put this directory on the path and copy nothing. A copy of
    stark.py in site-packages shadows the working file, and `stark` then runs old code
    until the next reinstall."""
    if not Path(sys.executable).with_name("stark").exists():
        pytest.skip("project not installed in this environment (uv sync installs it)")
    out = subprocess.run(
        [sys.executable, "-c", "import stark, companion; print(stark.__file__); "
                               "print(companion.__file__)"],
        capture_output=True, text=True, timeout=60, check=True, cwd=tmp_path)
    here = Path(__file__).resolve().parents[1]
    found = [Path(line).resolve() for line in out.stdout.split()]
    if found[0].parent != here:
        pytest.skip("installed from a wheel, not editable")
    assert found == [here / "stark.py", here / "companion.py"]
    site = [p for p in map(Path, sys.path) if p.name == "site-packages"]
    assert not any((p / name).exists() for p in site for name in ("stark.py", "companion.py"))


def test_text_output_lists_every_check_with_a_tally(tmp_path, capsys):
    code, out = run(capsys, "--db", str(tmp_path / "runtime.db"), "doctor", "--offline")
    assert code == 0
    lines = out.strip().splitlines()
    assert lines[0].startswith("ok    python")
    assert lines[-1].endswith("skip") or "ok" in lines[-1]
