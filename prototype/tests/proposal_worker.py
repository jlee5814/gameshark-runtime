"""Subprocess worker that decides or runs one proposal and SIGKILLs itself.

The parent filed the proposal (and, for the run labels, approved it). This process
acquires the lease, acts, and dies at the label with no cleanup.

Invoked as: python proposal_worker.py <runtime_db> <url> <dedups> <lookup> <label> <act>
    act = approve: decide proposal 1 from the mac, then pump
    act = run:     pump only
"""

from __future__ import annotations

import os
import signal
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gameshark.supervisor import AgentSupervisor
from sims.webhook import Contract
from tests.proposal_runtime import boot


class KillSupervisor(AgentSupervisor):
    kill_label = ""

    def _maybe_crash(self, label: str) -> None:
        if label == self.kill_label:
            sys.stdout.flush()
            os.kill(os.getpid(), signal.SIGKILL)


def main() -> None:
    runtime_db, url, dedups, lookup, label, act = sys.argv[1:7]
    KillSupervisor.kill_label = label
    sup = boot(runtime_db, url, Contract(dedups == "1", lookup == "1"), cls=KillSupervisor,
               timeout_s=30.0)
    if act == "approve":
        row = sup.approvals.get(1)
        gen = sup.presence.current().generation
        sup.approvals.decide("mac", gen, "op-kill", 1, "approve", row["digest"])
    sup.pump_proposals()
    sys.exit(99)                      # no kill fired: flags a broken test setup


if __name__ == "__main__":
    main()
