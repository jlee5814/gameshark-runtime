"""Subprocess worker that delivers one webhook and dies by SIGKILL.

It starts a supervisor on the real clock with a WebhookAdapter pointed at the parent's
loopback receiver, records its identity, and submits one delivery. With a crash label it
kills itself at that journal crash point, so no cleanup runs. With the label `none` it
never kills itself: the parent kills it from outside while the receiver holds the answer,
which is the one window a self inflicted kill cannot reach, a request that landed and an
answer that was never read.

Invoked as: python webhook_worker.py <runtime_db> <url> <dedups> <lookup> <kill_label> <uuid_out>
"""

from __future__ import annotations

import os
import signal
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gameshark.supervisor import AgentSupervisor
from sims.webhook import Contract, WebhookAdapter, WebhookClient, webhook_event
from tests.helpers import HOST


class KillSupervisor(AgentSupervisor):
    kill_label = ""

    def _maybe_crash(self, label: str) -> None:
        if label == self.kill_label:
            sys.stdout.flush()
            os.kill(os.getpid(), signal.SIGKILL)


def main() -> None:
    runtime_db, url, dedups, lookup, kill_label, uuid_out = sys.argv[1:7]

    sup = KillSupervisor(db_path=runtime_db, agent_id="stark", owner_token=HOST)
    sup.kill_label = kill_label
    sup.add_adapter(WebhookAdapter(WebhookClient(url, timeout_s=30.0),
                                   Contract(dedups == "1", lookup == "1")))
    sup.start()
    Path(uuid_out).write_text(sup.identity.uuid, encoding="utf8")

    sup.submit(webhook_event("build", "42", {"state": "green"}))
    sys.exit(99)                      # no kill fired: flags a broken test setup


if __name__ == "__main__":
    main()
