"""Subprocess that acks one system notice, then SIGKILLs itself.

The ack transaction commits before the kill, so a restart must see the notice done and
must not offer it again. Nothing here posts to an OS; the ack is the authorization.

Invoked as: python notice_ack_worker.py <runtime_db> <notice_id>
"""

from __future__ import annotations

import os
import signal
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gameshark.notices import acknowledge
from gameshark.supervisor import AgentSupervisor
from tests.helpers import HOST


def main() -> None:
    runtime_db, notice_id = sys.argv[1:3]
    sup = AgentSupervisor(db_path=runtime_db, agent_id="stark", owner_token=HOST)
    sup.enable_presence("mac")
    sup.start()
    presence = sup.presence
    assert presence is not None
    fresh = acknowledge(
        sup.conn, sup.agent_id, sup.lease, sup.generation, presence, "mac",
        presence.current().generation, notice_id, sup.clock,
    )
    if not fresh:
        sys.exit(98)                     # already done: the kill would not prove the ack
    sys.stdout.flush()
    os.kill(os.getpid(), signal.SIGKILL)


if __name__ == "__main__":
    main()
