"""Shared setup for proposal tests: a supervisor that carries the loopback chip.

The receiver is tests/webhook_fixture.py over real HTTP, so a decision here ends in a
socket, and a test counts consequences at the receiver instead of calls in the sender.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gameshark.approvals import Rule
from gameshark.chips import ChipRegistry
from gameshark.store import write_txn
from gameshark.supervisor import AgentSupervisor
from sims.webhook import Contract, WebhookClient
from sims.webhook_chip import NAME, WebhookChip

AGENT = "stark"
HOST = "stark-host"
REPO = "acme/widget"


def check_of(note) -> dict | None:
    """Typed fields from a ci_failure update. The check's name is the second word of the
    runtime's own reason line; the summary, which may carry a stranger's text, is unused."""
    words = note["reason"].split()
    if len(words) < 2 or words[0] != "CI":
        return None
    return {"repo": note["repo"], "pr": note["pr"], "check": words[1]}


RULES = (Rule("ci_failure", NAME, check_of),)


def boot(db, url: str, contract: Contract, *, clock=None, crash_at=None, owner: str = HOST,
         lease_ttl_s: float = 30.0, applies=None, presence: bool = True, chip: bool = True,
         ttl_s: float = 1800.0, refusal_limit: int = 3, cls=AgentSupervisor,
         timeout_s: float = 2.0) -> AgentSupervisor:
    sup = cls(db_path=db, agent_id=AGENT, owner_token=owner, clock=clock, crash_at=crash_at,
              lease_ttl_s=lease_ttl_s, refusal_limit=refusal_limit)
    if presence:
        sup.enable_presence("mac")
    chips = [WebhookChip(WebhookClient(url, timeout_s=timeout_s), contract, applies)]
    sup.enable_chips(ChipRegistry(chips if chip else []), rules=RULES, ttl_s=ttl_s)
    sup.start()
    return sup


def note(sup: AgentSupervisor, key: str = "n1", *, kind: str = "ci_failure",
         repo: str = REPO, pr: int = 42, check: str = "test", summary: str = "test failure",
         at: float | None = None) -> str:
    """One update in the feed, as the monitor files it."""
    with write_txn(sup.conn):
        sup.conn.execute(
            "INSERT INTO notifications(op_key, repo, pr, kind, event_id, summary, reason, "
            "created) VALUES(?,?,?,?,?,?,?,?)",
            (key, repo, pr, kind, f"ev-{key}", summary, f"CI {check} concluded failure",
             sup.clock.now() if at is None else at))
    return key


def due(sup: AgentSupervisor) -> list[tuple[int, str]]:
    """Pump with every retry time treated as reached."""
    sup.approvals._retry_at.clear()
    return sup.pump_proposals()
