"""Webhook delivery: the effect journal against a write destination over real HTTP.

The v0.1 journal was proven against destinations that are SQLite files in the same test.
This adapter sends the same intent, dispatch, outcome sequence over a socket, where a
request can land while its answer is lost, and where a destination may or may not
deduplicate or answer a lookup. No shipped command registers it. `stark effects`
reads and resolves journal rows and does not send to a receiver. The tests drive the
adapter against a loopback fixture (tests/webhook_fixture.py).

Wire contract, the receiver's side:

    POST {base}                     JSON body
        Idempotency-Key: <op key>   the stable operation id, the same on every attempt
        X-GameShark-Fence: <n>      the sender's lease generation
      2xx {"id": ...}               delivered (or, for a deduplicating receiver, replayed)
      409 {"error": "stale_fence"}  a newer generation already delivered this operation
    GET {base}/<op key>             lookup, only where the receiver offers one
      200 {"id": ...}               delivered
      404 {"found": false}          not delivered

What the runtime can promise depends on what the receiver does, and the operator states
that as a Contract. The adapter never infers it.

    dedups  lookup   reconcile after an interrupted delivery        consequence
    yes     yes      lookup; adopt when found, else send again      exactly once
    yes     no       send again under the same key                  exactly once
    no      yes      lookup; adopt when found, else send again      exactly once only if
                                                                    lookup reads its own
                                                                    writes; a lagging
                                                                    lookup duplicates
    no      no       refuse to guess: block for the operator        at most once; an
                                                                    effect that never
                                                                    left may block too

A plain 404 is not proof of absence. Only the body {"found": false} is read as ABSENT, so
a receiver without the lookup route, declared with lookup by mistake, yields UNKNOWN and
a block instead of a second delivery.

An outage is not ambiguity and not a refusal. A connection that never opened, a timeout,
a reset, a 408, a 425, a 429, or a 5xx raises EffectUnavailable: the effect stays pending,
the refusal streak resets, and the next attempt reconciles before it sends.

A refusal is a 4xx that applied nothing and rejected the request, other than the
transient 408, 425, and 429. 401, 403, 404, 405, 410, and 422 are definitive: the
effect dead-letters on that attempt. Any other such 4xx, except 409 stale_fence,
counts toward the consecutive limit and dead-letters at N. 409 stale_fence is a stale
owner, not a refusal of the effect.

A 3xx is not a refusal. This client never follows a redirect. A 303 after POST often
means the destination already applied the effect, so the answer is ambiguous: the
effect blocks, the same as an UNKNOWN probe, and is never dead-lettered.

A lookup that is not a found id, not 404 {"found": false}, and not a transient status
is UNKNOWN. That blocks. It is never counted as a refusal and never dead-lettered.

Not here: request signing, redirects (never followed), proxies (never read).
"""

from __future__ import annotations

import http.client
import json
import urllib.parse
from dataclasses import dataclass

from gameshark.adapters import AdapterContext
from gameshark.effects import Effect, ProbeResult
from gameshark.errors import AmbiguousEffect, EffectRefused, EffectUnavailable, StaleFenceRejected
from gameshark.inference.openai_compat import Connect, Endpoint, default_connect

MAX_BODY = 64 * 1024
DEFAULT_RETRY_AFTER = 5.0
MAX_RETRY_AFTER = 300.0
REFUSED_RETRY_AFTER = 60.0     # a refusal still under the dead-letter limit
# The same request cannot succeed later. Any other rejecting 4xx counts toward N.
# A 3xx is not in this set: it is ambiguous and blocks.
DEFINITIVE_STATUS = frozenset({401, 403, 404, 405, 410, 422})
IDEMPOTENCY_HEADER = "Idempotency-Key"
FENCE_HEADER = "X-GameShark-Fence"


@dataclass(frozen=True)
class Contract:
    """What the operator asserts about the receiver. Wrong assertions void the guarantee."""

    dedups: bool      # a repeated Idempotency-Key is a no op that returns the first id
    lookup: bool      # GET {base}/<key> answers 200, or 404 with {"found": false}


class NotSent(EffectUnavailable):
    """The connection never opened, so no byte of the request left this process."""


class WebhookClient:
    """One connection per request, stdlib only. Follows no redirect and reads no proxy."""

    def __init__(self, base_url: str, timeout_s: float = 10.0,
                 _connect: Connect | None = None) -> None:
        self.endpoint = Endpoint.parse(base_url)
        self.timeout_s = timeout_s
        self._connect = _connect or default_connect

    def _open(self) -> http.client.HTTPConnection:
        conn = self._connect(self.endpoint, self.timeout_s)
        try:
            conn.connect()
        except OSError as exc:
            conn.close()
            raise NotSent(f"{self.endpoint.url} unreachable: {type(exc).__name__}") from None
        return conn

    def _exchange(self, method: str, path: str, headers: dict[str, str],
                  body: bytes | None) -> tuple[int, dict[str, str], object]:
        conn = self._open()
        try:
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            raw = resp.read(MAX_BODY + 1)
        except (OSError, http.client.HTTPException) as exc:
            # Bytes may have left: the receiver may have acted. The caller must reconcile.
            raise EffectUnavailable(
                f"{method} {self.endpoint.url} interrupted: {type(exc).__name__}") from None
        finally:
            conn.close()
        try:
            data = json.loads(raw) if raw and len(raw) <= MAX_BODY else None
        except ValueError:
            data = None
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, data

    @staticmethod
    def _retry_after(headers: dict[str, str]) -> float:
        try:
            return min(max(float(headers.get("retry-after", "")), 0.0), MAX_RETRY_AFTER)
        except ValueError:
            return DEFAULT_RETRY_AFTER

    def deliver(self, key: str, body: dict, fence: int) -> str:
        """POST one delivery under its key and fence. Return the receiver's delivery id."""
        payload = json.dumps(body, sort_keys=True, ensure_ascii=False).encode()
        headers = {"Content-Type": "application/json", "Accept": "application/json",
                   "Content-Length": str(len(payload)), "User-Agent": "gameshark-stark",
                   IDEMPOTENCY_HEADER: key, FENCE_HEADER: str(fence)}
        status, rh, data = self._exchange("POST", self.endpoint.path or "/", headers, payload)
        if 200 <= status < 300:
            ext = data.get("id") if isinstance(data, dict) else None
            return str(ext) if ext else key
        if status == 409 and isinstance(data, dict) and data.get("error") == "stale_fence":
            raise StaleFenceRejected(f"receiver rejected fence {fence} for {key}")
        if status in (408, 425, 429) or status >= 500:
            raise EffectUnavailable(f"receiver answered {status} for {key}",
                                    self._retry_after(rh))
        if 300 <= status < 400:
            # Never followed. A 303 after POST often means the effect already landed,
            # so this is ambiguous: block, and do not count it as a refusal.
            raise AmbiguousEffect(
                f"receiver answered {status} for {key}; redirect not followed")
        if status >= 400:
            # 4xx other than the transient statuses above applied nothing.
            raise EffectRefused(f"receiver refused {key} with {status}",
                                definitive=status in DEFINITIVE_STATUS,
                                retry_after=REFUSED_RETRY_AFTER)
        raise EffectUnavailable(f"receiver answered {status} for {key}",
                                self._retry_after(rh))

    def lookup(self, key: str) -> ProbeResult:
        """Ask the receiver whether key was delivered. Never reads a bare 404 as absent."""
        path = f"{self.endpoint.path}/{urllib.parse.quote(key, safe='')}"
        status, rh, data = self._exchange("GET", path, {"Accept": "application/json",
                                                        "User-Agent": "gameshark-stark"}, None)
        if status == 200 and isinstance(data, dict) and data.get("id"):
            return ProbeResult.found(str(data["id"]))
        if status == 404 and isinstance(data, dict) and data.get("found") is False:
            return ProbeResult.absent()
        if status in (408, 425, 429) or status >= 500:
            raise EffectUnavailable(f"lookup of {key} answered {status}",
                                    self._retry_after(rh))
        # A bare 404, a 4xx, a redirect, or an unreadable body is not proof of absence.
        return ProbeResult.unknown()


def webhook_event(topic: str, ref: str, body: dict | None = None) -> dict:
    return {"event_id": f"ev-webhook-{topic}-{ref}", "adapter": "webhook", "type": "notify",
            "payload": {"topic": topic, "ref": ref, "body": body or {}}}


def op_key(topic: str, ref: str) -> str:
    return f"webhook:{topic}:{ref}"


class WebhookAdapter:
    name = "webhook"
    required_caps = frozenset({"webhook.deliver"})

    def __init__(self, client: WebhookClient, contract: Contract) -> None:
        self.client = client
        self.contract = contract
        self.ctx: AdapterContext | None = None
        # Keys whose last attempt in this process never opened a connection. Memory only:
        # after a crash the knowledge is gone and the cautious path applies.
        self._never_sent: set[str] = set()

    def init(self, ctx: AdapterContext) -> None:
        self.ctx = ctx

    def reconnect(self, ctx: AdapterContext) -> None:
        self.ctx = ctx

    def teardown(self) -> None:
        pass

    # ------------------------------------------------------------------ effect
    def _probe(self, key: str, fresh: bool) -> ProbeResult:
        if self.contract.lookup:
            return self.client.lookup(key)
        if self.contract.dedups:
            # No lookup, but a repeat is a no op: sending again under the key reconciles.
            return ProbeResult.absent()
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

    def _effect(self, topic: str, ref: str, body: dict, rid: str, fresh: bool,
                inbox_event_id: str | None = None) -> Effect:
        key = op_key(topic, ref)
        intent = {"adapter": self.name, "topic": topic, "ref": ref, "body": body,
                  "responsibility_id": rid, "closes_responsibility": True}
        if inbox_event_id:
            intent["inbox_event_id"] = inbox_event_id
        return Effect(key=key, intent=intent, required_cap="webhook.deliver",
                      adapter=self.name,
                      do=lambda fence: self._do(key, body, fence),
                      probe=lambda: self._probe(key, fresh))

    def build_effect(self, intent: dict) -> Effect:
        """Rebuild a journaled effect on recovery. Its intent already existed, so it is
        never fresh: a receiver that cannot confirm it blocks it."""
        return self._effect(intent["topic"], intent["ref"], intent["body"],
                            intent["responsibility_id"], fresh=False,
                            inbox_event_id=intent.get("inbox_event_id"))

    def on_event(self, event: dict) -> None:
        assert self.ctx is not None
        if "webhook.deliver" not in self.ctx.caps:
            raise PermissionError("webhook adapter lacks webhook.deliver")
        p = event["payload"]
        topic, ref, body = p["topic"], str(p["ref"]), p.get("body") or {}
        key = op_key(topic, ref)
        self.ctx.responsibilities.upsert(key, kind="webhook-delivery",
                                         payload={"topic": topic, "ref": ref}, state="active")
        # Fresh means no intent was ever journaled for this operation, so no earlier
        # process can have dispatched it. The single writer lease makes this read safe.
        fresh = self.ctx.conn.execute(
            "SELECT 1 FROM effects WHERE key=?", (key,)).fetchone() is None
        try:
            self.ctx.emit_effect(self._effect(topic, ref, body, key, fresh,
                                              event["event_id"]))
        except AmbiguousEffect:
            self.ctx.responsibilities.transition(key, "blocked", checkpoint="ambiguous")
            raise
        self.ctx.responsibilities.transition(key, "done", checkpoint="delivered")
