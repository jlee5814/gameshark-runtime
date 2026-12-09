"""A chip over the loopback webhook contract: the approval path against real HTTP.

No shipped command registers it. The tests carry it against tests/webhook_fixture.py, so
every guarantee the journal states for a write destination (sims/webhook.py) is exercised
with a proposal and an operator's decision on top. The first chip that reaches a real
service is a later step; see architecture/stark-approvals.md.
"""

from __future__ import annotations

from collections.abc import Callable

from gameshark.chips import Prepared
from gameshark.effects import ProbeResult
from gameshark.errors import EffectUnavailable
from sims.webhook import Contract, NotSent, WebhookClient

NAME = "webhook.notify"


class WebhookChip:
    name = NAME
    undo = "Nothing to undo: the receiver only records the delivery."

    def __init__(self, client: WebhookClient, contract: Contract,
                 applies: Callable[[dict], bool] | None = None) -> None:
        self.client = client
        self.contract = contract
        self._applies = applies or (lambda _params: True)
        # Keys whose last attempt in this process never opened a connection. Memory only.
        self._never_sent: set[str] = set()

    def validate(self, params: dict) -> dict:
        repo, pr, check = params.get("repo"), params.get("pr"), params.get("check")
        if not isinstance(repo, str) or not repo or len(repo) > 200:
            raise ValueError("repo is a short string")
        if isinstance(pr, bool) or not isinstance(pr, int) or pr <= 0:
            raise ValueError("pr is a positive integer")
        if not isinstance(check, str) or not check or len(check) > 100:
            raise ValueError("check is a short string")
        return {"repo": repo, "pr": pr, "check": check}

    def title(self, params: dict) -> str:
        return f"Notify the hook about {params['check']}"

    def detail(self, params: dict) -> str:
        return f"{params['repo']} #{params['pr']}"

    def applies(self, params: dict) -> bool:
        return self._applies(params)

    def prepare(self, key: str, params: dict, fresh: bool) -> Prepared:
        body = {"chip": NAME, **params}
        return Prepared(do=lambda fence: self._do(key, body, fence),
                        probe=lambda: self._probe(key, fresh))

    # The same table as WebhookAdapter: what can be concluded depends on the contract.
    def _probe(self, key: str, fresh: bool) -> ProbeResult:
        if self.contract.lookup:
            return self.client.lookup(key)
        if self.contract.dedups:
            return ProbeResult.absent()         # a repeat is a no op: sending reconciles
        if fresh or key in self._never_sent:
            return ProbeResult.absent()         # provably nothing left this process
        return ProbeResult.unknown()            # may have landed; cannot ask; never guess

    def _do(self, key: str, body: dict, fence: int) -> str:
        try:
            ext = self.client.deliver(key, body, fence)
        except NotSent:
            self._never_sent.add(key)
            raise
        except EffectUnavailable:
            self._never_sent.discard(key)
            raise
        self._never_sent.discard(key)
        return ext
