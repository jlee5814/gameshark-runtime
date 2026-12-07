"""Subprocess worker for a revoked-grant dead letter.

detect: the effect is already pending and the grant is already revoked. start() reads
the grant and SIGKILLs itself before the dead-letter write commits. No request is sent.

retry: the effect is already dead_letter. This process restores the grant, resolves
--retry, and SIGKILLs itself after that commit and before any dispatch.

Invoked as: python revoke_worker.py <runtime_db> <url> <mode>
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
    runtime_db, url, mode = sys.argv[1:4]
    sup = KillSupervisor(db_path=runtime_db, agent_id=AGENT, owner_token=HOST)
    if mode == "detect":
        sup.kill_label = "V_mid_revoke"
        sup.add_adapter(WebhookAdapter(WebhookClient(url, timeout_s=30.0),
                                       Contract(dedups=True, lookup=True)))
        sup.start()
    elif mode == "retry":
        sup.kill_label = "R_after_resolve"
        sup.add_adapter(WebhookAdapter(WebhookClient(url, timeout_s=30.0),
                                       Contract(dedups=True, lookup=True)))
        sup.start()
        sup.grant("webhook", "webhook.deliver")
        sup.resolve_effect(KEY, "retry", note="operator checked")
    else:
        sys.exit(2)
    sys.exit(99)                      # the kill did not fire


if __name__ == "__main__":
    main()
