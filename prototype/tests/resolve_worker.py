"""Subprocess worker that resolves one blocked effect and SIGKILLs itself.

The parent has already blocked the effect. This process acquires the lease, resolves,
and dies with no cleanup. R_mid_resolve is inside the resolution transaction, before
commit. R_after_resolve is after that commit and before any dispatch. Neither label
sends a request.

Invoked as: python resolve_worker.py <runtime_db> <url> <choice> <kill_label>
"""

from __future__ import annotations

import os
import signal
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gameshark.supervisor import AgentSupervisor
from sims.webhook import Contract, WebhookAdapter, WebhookClient, op_key
from tests.helpers import AGENT, HOST

KEY = op_key("build", "42")


class KillSupervisor(AgentSupervisor):
    kill_label = ""

    def _maybe_crash(self, label: str) -> None:
        if label == self.kill_label:
            sys.stdout.flush()
            os.kill(os.getpid(), signal.SIGKILL)


def main() -> None:
    runtime_db, url, choice, kill_label = sys.argv[1:5]
    sup = KillSupervisor(db_path=runtime_db, agent_id=AGENT, owner_token=HOST)
    sup.kill_label = kill_label
    sup.add_adapter(WebhookAdapter(WebhookClient(url, timeout_s=30.0),
                                   Contract(dedups=True, lookup=True)))
    sup.start()
    sup.resolve_effect(KEY, choice, note="operator checked")
    sys.exit(99)                      # the kill did not fire


if __name__ == "__main__":
    main()
