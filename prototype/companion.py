"""Companion feed: the local delivery surface for Stark's updates.

Writes are deduplicated by op_key, so a logical GitHub event shows exactly once even if
the notification effect is retried during recovery. The feed survives restart because it
lives in the same durable database. Each row stays unread until acknowledged, so an
update delivered while nobody watched the terminal waits instead of scrolling away.

An optional on_new hook fires only after a row is newly inserted. It is a listener for
the process that wrote the row, not the system notification: that notice is inserted in
the same transaction as the row (gameshark.notices) and posted later by the surface that
holds presence.

Run the feed view: uv run python companion.py <runtime_db>
"""

from __future__ import annotations

import sqlite3
import sys
import time
from collections.abc import Callable
from pathlib import Path

from gameshark.notices import insert_feed
from gameshark.store import write_txn


class Companion:
    """Durable notification sink. Reuses the runtime connection; op_key is the dedup anchor."""

    def __init__(self, conn: sqlite3.Connection,
                 on_new: Callable[[dict], None] | None = None,
                 fenced: Callable[[Callable[[sqlite3.Connection], int]], int] | None = None,
                 agent_id: str | None = None,
                 ) -> None:
        self.conn = conn
        self.on_new = on_new
        # Runs the insert inside the owner's lease guarded transaction, so a worker that
        # lost its lease after checkpointing intent cannot deliver (destination fencing).
        self.fenced = fenced
        self.agent_id = agent_id

    def write(self, op_key: str, repo: str, pr: int, kind: str, event_id: str,
              summary: str, reason: str, fence: int = 0, url: str | None = None) -> str:
        # Idempotent by op_key; a retried delivery is a no op. The system notice is the
        # same transaction, so a committed feed row always has its notice.
        agent_id = self.agent_id

        def _insert(conn: sqlite3.Connection) -> int:
            created = time.time()
            inserted = conn.execute(
                "INSERT OR IGNORE INTO notifications(op_key, repo, pr, kind, event_id, "
                "summary, reason, created, url) VALUES(?,?,?,?,?,?,?,?,?)",
                (op_key, repo, pr, kind, event_id, summary, reason, created, url),
            ).rowcount
            if inserted == 1 and agent_id is not None:
                insert_feed(conn, agent_id, op_key, repo, pr, summary, created)
            return inserted

        if self.fenced:
            inserted = self.fenced(_insert)
        else:
            with write_txn(self.conn):
                inserted = _insert(self.conn)
        if inserted == 1 and self.on_new is not None:
            try:
                self.on_new({"repo": repo, "pr": pr, "kind": kind, "summary": summary,
                             "reason": reason, "url": url})
            except Exception:  # noqa: S110
                pass                      # a banner failure never fails a durable delivery
        return op_key

    def has(self, op_key: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM notifications WHERE op_key=?", (op_key,)
        ).fetchone()
        return row is not None

    def count(self, op_key: str) -> int:
        return self.conn.execute(
            "SELECT COUNT(*) AS c FROM notifications WHERE op_key=?", (op_key,)
        ).fetchone()["c"]

    def feed(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT rowid AS id, * FROM notifications ORDER BY created, op_key"
        ).fetchall()

    def unread(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT rowid AS id, * FROM notifications WHERE read_at IS NULL "
            "ORDER BY created, op_key"
        ).fetchall()

    def ack(self, ids: list[int] | None = None) -> int:
        """Mark rows read. None acknowledges everything unread."""
        now = time.time()
        if ids is None:
            cur = self.conn.execute(
                "UPDATE notifications SET read_at=? WHERE read_at IS NULL", (now,))
        else:
            marks = ",".join("?" for _ in ids)
            cur = self.conn.execute(
                f"UPDATE notifications SET read_at=? WHERE read_at IS NULL AND rowid IN ({marks})",
                (now, *ids),
            )
        return cur.rowcount


def render(rows: list[sqlite3.Row]) -> str:
    if not rows:
        return "(no updates)"
    lines = []
    for r in rows:
        mark = " " if r["read_at"] else "*"
        when = time.strftime("%m-%d %H:%M", time.localtime(r["created"]))
        lines.append(f"{mark} {r['id']:>4} {when} [{r['kind']}] {r['repo']}#{r['pr']}  "
                     f"{r['summary']}")
        if r["url"]:
            lines.append(f"{'':12}{r['url']}")
    return "\n".join(lines)


def _render(db_path: str) -> None:
    from gameshark.store import connect

    conn = connect(db_path)                  # applies additive migrations to older files
    rows = Companion(conn).feed()
    print(f"Companion feed ({len(rows)} updates)" if rows else "(no updates yet)")
    if rows:
        print(render(rows))


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("usage: python companion.py <runtime_db>")
        raise SystemExit(2)
    _render(str(Path(sys.argv[1])))
