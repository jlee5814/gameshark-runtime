"""Read only preflight for a Stark host: what `stark doctor` prints.

Every check observes and none repairs. The doctor never creates the database, the lock
file, the gateway directory, or the token; it opens an existing database through a read
only SQLite connection, so it applies no schema and no migration and changes no byte of
the file. SQLite itself may leave an empty -wal and a -shm sidecar beside a WAL database
that had none; they hold no data and the next writer reuses them. The only bytes the
doctor sends are one GET {base}/models to the inference endpoint the operator named, and
one authenticated ping to a daemon that is already serving; --offline skips both.

A check ends in one of four states:

    ok     the requirement holds
    warn   Stark runs, with a named limitation
    fail   a command the operator asked about cannot work as configured
    skip   not examined (offline, or not applicable on this host)

The exit code is 1 when any check fails and 0 otherwise. No check prints a secret: the
GitHub token and the gateway token are reported by source and file mode, never by value.
"""

from __future__ import annotations

import fcntl
import os
import platform
import shutil
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

OK, WARN, FAIL, SKIP = "ok", "warn", "fail", "skip"

MIN_PYTHON = (3, 12)
MIN_SQLITE = (3, 24, 0)       # upsert (ON CONFLICT ... DO UPDATE), which the journals use
CORE_TABLES = ("identity", "lease", "responsibilities", "events", "effects")
PROBE_TIMEOUT_S = 3.0


@dataclass(frozen=True)
class Check:
    name: str
    status: str
    detail: str

    def as_dict(self) -> dict:
        return {"name": self.name, "status": self.status, "detail": self.detail}


# ---------------------------------------------------------------------- host
def check_python() -> Check:
    have = sys.version_info[:3]
    text = ".".join(map(str, have))
    if have[:2] < MIN_PYTHON:
        return Check("python", FAIL, f"{text}; needs {MIN_PYTHON[0]}.{MIN_PYTHON[1]} or newer")
    return Check("python", OK, text)


def check_sqlite() -> Check:
    have = sqlite3.sqlite_version_info
    if have < MIN_SQLITE:
        need = ".".join(map(str, MIN_SQLITE))
        return Check("sqlite", FAIL, f"{sqlite3.sqlite_version}; needs {need} or newer")
    return Check("sqlite", OK, sqlite3.sqlite_version)


def check_platform() -> Check:
    system = platform.system()
    if system == "Darwin":
        return Check("platform", OK, "macOS: runtime, banners, StarkMac, Stark Pocket build")
    return Check("platform", WARN,
                 f"{system}: the runtime and its tests run here; banners (--notify), "
                 "StarkMac, and the Stark Pocket build need macOS")


def check_swift(which: Callable[[str], str | None] = shutil.which) -> Check:
    if platform.system() != "Darwin":
        return Check("swift", SKIP, "StarkMac builds on macOS only")
    if which("swift") is None:
        return Check("swift", WARN, "not found; mac/scripts/build-app.sh needs the Swift "
                                    "toolchain (Xcode or its command line tools)")
    return Check("swift", OK, "found")


# ---------------------------------------------------------------------- durable state
def daemon_running(db: Path) -> bool:
    """Whether a serving process holds the instance lock. Creates and writes nothing."""
    try:
        fd = os.open(f"{db}.lock", os.O_RDONLY)
    except OSError:
        return False                                  # no lock file: nothing ever served
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def _open_read_only(db: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=3.0)
    conn.row_factory = sqlite3.Row
    return conn


def check_database(db: Path, agent_id: str, now: float | None = None) -> list[Check]:
    """Identity, lease, and outstanding work, read from the file without changing it."""
    now = time.time() if now is None else now
    if not db.exists():
        parent = next((p for p in (db.parent, *db.parent.parents) if p.exists()), None)
        if parent is None or not os.access(parent, os.W_OK):
            return [Check("database", FAIL, f"{db} is missing and {parent} is not writable")]
        return [Check("database", OK, f"{db} not created yet; watch or run creates it")]
    try:
        conn = _open_read_only(db)
    except sqlite3.Error as e:
        return [Check("database", FAIL, f"{db} cannot be opened read only: {e}")]
    try:
        try:
            tables = {r["name"] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
        except sqlite3.Error as e:
            return [Check("database", FAIL, f"{db} is not a readable SQLite database: {e}")]
        missing = [t for t in CORE_TABLES if t not in tables]
        if missing:
            return [Check("database", FAIL,
                          f"{db} lacks the runtime tables {', '.join(missing)}")]
        out = [Check("database", OK, str(db))]
        ident = conn.execute("SELECT uuid FROM identity WHERE agent_id=?",
                             (agent_id,)).fetchone()
        out.append(Check("identity", OK, ident["uuid"] if ident
                         else "not assigned yet; the first start assigns it once"))
        out.append(_lease_check(conn, agent_id, now))
        out.extend(_work_checks(conn, agent_id, tables))
        return out
    finally:
        conn.close()


def _lease_check(conn: sqlite3.Connection, agent_id: str, now: float) -> Check:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(lease)")}
    row = conn.execute("SELECT * FROM lease WHERE agent_id=?", (agent_id,)).fetchone()
    if row is None:
        return Check("lease", OK, "never acquired")
    state = row["state"] if "state" in cols else "held"
    if row["expires_at"] > now and row["owner_token"]:
        left = row["expires_at"] - now
        return Check("lease", OK, f"generation {row['generation']} {state} by "
                                  f"{row['owner_token']}, {left:.0f}s left")
    return Check("lease", OK, f"generation {row['generation']} free")


def _work_checks(conn: sqlite3.Connection, agent_id: str, tables: set[str]) -> list[Check]:
    resp = dict(conn.execute("SELECT state, COUNT(*) FROM responsibilities WHERE agent_id=? "
                             "GROUP BY state", (agent_id,)).fetchall())
    blocked = [r["id"] for r in conn.execute(
        "SELECT id FROM responsibilities WHERE agent_id=? AND state='blocked' ORDER BY id",
        (agent_id,))]
    summary = ", ".join(f"{n} {s}" for s, n in sorted(resp.items())) or "none"
    out = [Check("responsibilities", WARN if blocked else OK,
                 summary + (f"; blocked: {', '.join(blocked)}" if blocked else ""))]

    eff = dict(conn.execute("SELECT status, COUNT(*) FROM effects WHERE agent_id=? "
                            "GROUP BY status", (agent_id,)).fetchall())
    stuck = eff.get("blocked", 0) + eff.get("dead_letter", 0)
    detail = ", ".join(f"{n} {s}" for s, n in sorted(eff.items())) or "none"
    if eff.get("blocked", 0):
        detail += "; a blocked effect could not be confirmed at its destination and is " \
                  "never retried without an operator decision (`stark effects resolve`)"
    if eff.get("dead_letter", 0):
        detail += "; a dead letter (destination refusal or revoked grant) needs " \
                  "`stark effects resolve`"
    out.append(Check("effects", WARN if stuck else OK, detail))

    pending = conn.execute("SELECT COUNT(*) FROM events WHERE status='pending'").fetchone()[0]
    out.append(Check("inbox", OK, f"{pending} pending events"))
    if "handoffs" in tables:
        drafts = conn.execute("SELECT COUNT(*) FROM handoffs WHERE agent_id=? AND "
                              "draft_state='pending'", (agent_id,)).fetchone()[0]
        if drafts:
            out.append(Check("drafts", WARN, f"{drafts} carried drafts no surface "
                                             "confirmed; see `stark drafts`"))
    return out


def check_daemon(db: Path) -> Check:
    if daemon_running(db):
        return Check("daemon", OK, "running")
    return Check("daemon", OK, "not running")


# ---------------------------------------------------------------------- credentials
def check_github_token(env=os.environ, which: Callable[[str], str | None] = shutil.which,
                       run=subprocess.run) -> Check:
    """Where the GitHub token would come from. The token itself is never read into output."""
    if env.get("GITHUB_TOKEN", "").strip():
        return Check("github token", OK, "from GITHUB_TOKEN")
    gh = which("gh")
    if gh:
        try:
            out = run([gh, "auth", "token"], capture_output=True, text=True, timeout=10,
                      check=False)
        except (OSError, subprocess.SubprocessError):
            out = None
        if out is not None and out.returncode == 0 and out.stdout.strip():
            return Check("github token", WARN,
                         "from the gh login, which usually carries write scope; Stark only "
                         "sends GET, and a fine grained read only token in GITHUB_TOKEN "
                         "narrows the credential too")
    return Check("github token", WARN, "none: set GITHUB_TOKEN or run `gh auth login` "
                                       "before watch or run")


# ---------------------------------------------------------------------- inference
def check_inference(url: str | None, model: str, offline: bool,
                    timeout_s: float = PROBE_TIMEOUT_S) -> Check:
    from gameshark.inference import OpenAICompatProvider
    from gameshark.inference.types import HealthStatus

    if not url:
        return Check("inference", WARN, "no endpoint: run needs --inference-url (or "
                                        "GAMESHARK_INFERENCE_URL), or --fake-model")
    try:
        provider = OpenAICompatProvider("doctor", url, model, 4096)
    except ValueError as e:
        return Check("inference", FAIL, f"{url} is refused: {e}")
    where = f"{url} ({provider.capabilities().locality.value})"
    if offline:
        return Check("inference", SKIP, f"{where} accepted; not probed (--offline)")
    health = provider.health(timeout_s)
    if health.status is HealthStatus.OK:
        return Check("inference", OK, f"{where} lists {model}")
    if health.status is HealthStatus.DEGRADED:
        return Check("inference", WARN,
                     f"{where} answers but does not list {model}; a server that loads on "
                     "the first request still serves it, any other needs the exact id")
    return Check("inference", FAIL, f"{where} is down: {health.detail}")


# ---------------------------------------------------------------------- gateway
def _private(path: Path, mask: int) -> str | None:
    st = path.stat()
    if st.st_uid != os.getuid():
        return f"{path} is owned by uid {st.st_uid}, not this user"
    if st.st_mode & mask:
        return f"{path} has mode {st.st_mode & 0o777:o}; others can reach it"
    return None


def check_gateway(db: Path, sock: Path, token: Path, offline: bool) -> Check:
    """The surface gateway's private directory and token, and a ping when it serves."""
    if not sock.parent.exists():
        return Check("gateway", OK, f"{sock.parent} not created yet; run creates it private")
    for path, mask in ((sock.parent, 0o077), (token, 0o077)):
        if not path.exists():
            continue
        problem = _private(path, mask)
        if problem:
            return Check("gateway", FAIL, problem)
    if not daemon_running(db):
        return Check("gateway", OK, f"{sock.parent} is private; no daemon is serving")
    if offline or not token.exists():
        return Check("gateway", SKIP, "a daemon is serving; not pinged")
    from gameshark.gateway_client import GatewayClient, GatewayError

    try:
        secret = bytes.fromhex(token.read_text().strip())
        with GatewayClient(sock, secret, "cli", timeout_s=2.0) as c:
            c.call("ping")
    except (OSError, ValueError, GatewayError) as e:
        return Check("gateway", FAIL, f"a daemon holds the lock but {sock} does not answer "
                                      f"({type(e).__name__}); it may run with --no-gateway "
                                      "or another --socket")
    return Check("gateway", OK, f"{sock} answers")


# ---------------------------------------------------------------------- report
def run_checks(db: Path, agent_id: str, sock: Path, token: Path, url: str | None,
               model: str, offline: bool) -> list[Check]:
    checks = [check_python(), check_sqlite(), check_platform()]
    checks += check_database(db, agent_id)
    checks += [check_daemon(db), check_github_token(), check_inference(url, model, offline),
               check_gateway(db, sock, token, offline), check_swift()]
    return checks


def exit_code(checks: list[Check]) -> int:
    return 1 if any(c.status == FAIL for c in checks) else 0


def render(checks: list[Check]) -> str:
    width = max(len(c.name) for c in checks)
    lines = [f"{c.status:<4}  {c.name:<{width}}  {c.detail}" for c in checks]
    counts = {s: sum(c.status == s for c in checks) for s in (OK, WARN, FAIL, SKIP)}
    lines.append("")
    lines.append(", ".join(f"{n} {s}" for s, n in counts.items() if n))
    return "\n".join(lines)
