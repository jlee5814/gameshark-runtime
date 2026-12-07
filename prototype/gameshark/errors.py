"""Typed errors for the runtime.

Each error marks a distinct control path the supervisor and tests reason about.
"""


class CrashInjected(Exception):
    """Raised at a labeled crash point to model abrupt process death.

    A test catches this, discards the supervisor, and builds a fresh one on the
    same database to model a restart. Nothing in memory carries over.
    """


class FencedError(Exception):
    """A write was attempted under a lease generation that is no longer current.

    The stale writer lost ownership; the commit is rejected and rolled back.
    """


class LeaseDenied(Exception):
    """Ownership could not be acquired because another holder owns a live lease."""


class AmbiguousEffect(Exception):
    """A remote probe could not confirm whether the effect landed.

    The runtime refuses to guess. The effect transitions to blocked and the
    owning responsibility escalates.
    """


class BlockedEffect(Exception):
    """A blocked, dead-lettered, or abandoned effect was dispatched without resolution."""


class EffectUnavailable(Exception):
    """The destination could not be reached to dispatch or to confirm an effect.

    Retryable, and nothing is assumed: the effect stays pending, its event stays
    unacknowledged, and the next attempt probes before it dispatches. This is not
    AmbiguousEffect, which is terminal: there the destination cannot confirm at all,
    here it only cannot confirm now. retry_after is the least delay before the owning
    event is handed back.
    """

    def __init__(self, message: str, retry_after: float = 5.0) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class EffectRefused(EffectUnavailable):
    """The destination rejected this attempt. Nothing landed.

    definitive: the same request cannot succeed later, so the effect dead-letters now.
    Otherwise the rejection counts toward the consecutive refusal limit and, under that
    limit, retries like any other EffectUnavailable. A transient failure is not a refusal,
    and an ambiguous probe is not either.
    """

    def __init__(self, message: str, *, definitive: bool = False,
                 retry_after: float = 60.0) -> None:
        super().__init__(message, retry_after)
        self.definitive = definitive


class DeadLetterEffect(Exception):
    """The effect will not be retried until an operator resolves it.

    Either the destination refused it, or its required grant was revoked. The effect row
    is already dead_letter. The inbox escalates the event the way it does for a block, so
    recovery does not dispatch it again. A revocation raises this before any external call.
    """


class ResolveRejected(ValueError):
    """An operator resolve was refused.

    The effect is missing, not blocked or dead-lettered, or already resolved with a
    different choice. A repeated identical choice is not this error: it is a no-op.
    """


class StaleFenceRejected(Exception):
    """The destination rejected a write carrying a fence older than one it already accepted.

    This is the destination side guarantee that local fencing alone cannot provide: it
    stops a stale worker from producing an external effect after another owner took over.
    """


class Draining(Exception):
    """The owner is draining and admits no new work.

    Retryable before dispatch: the work stays at its durable source (an unacknowledged
    event, a pending control request, unseen remote activity) and the successor takes it.
    """


class Cancelled(Exception):
    """In flight work stopped at a safe boundary because the drain deadline passed.

    Terminal for this process only. Nothing partial commits; the work stays durable and
    the successor replays it.
    """


class StalePresence(Exception):
    """A surface wrote under a presence generation it no longer holds.

    The surface was jacked out, or a jack reverted. It must resync from the runtime and
    render as a ghost; retrying under the same generation can never succeed.
    """


class HandoffConflict(Exception):
    """A jack was requested while another handoff is still open, or reused an id."""


class UncommittedOutput(Exception):
    """An effect cited model output whose call has not committed (R5).

    Model text reaches a consequential action only after its assistant message is durable.
    """
