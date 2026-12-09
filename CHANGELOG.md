# Changelog

Versions follow the runtime's own milestones. The package version lives in
`prototype/pyproject.toml`.

## Unreleased

### Added (Phase 5A, step 2)

- Proposals and operator approval in the runtime (`gameshark/approvals.py`,
  `gameshark/chips.py`): a slotted chip runs once, through the effect journal, only
  after the surface that holds Stark approves that one use. Tested against a loopback
  receiver. No shipped command carries a chip, and nothing new reaches the outside
  world. Design: `architecture/stark-approvals.md`.

### Added

- `stark effects list` and `stark effects list --blocked` (blocked and dead-lettered rows).
- `stark effects resolve <op_key> --landed | --retry | --abandon [--note TEXT]`. The choice,
  the lease owner, the time, and the note commit in the same fenced transaction as the
  effect's new state. `--landed` marks it done and does not send. `--retry` arms the same
  operation key for the checkpoint-before-effect path; the destination's dedup still
  applies. `--abandon` is terminal and is never dispatched, and a duty that owns the
  effect ends instead of staying open. A stale generation commits nothing. The same choice
  again is a no-op. A conflicting choice is refused. Resolving a row that is not blocked
  or dead-lettered is refused.
- Dead letter. A definitive destination rejection, or N consecutive refusals (default 3,
  `refusal_limit` on the supervisor), moves the effect to `dead_letter` instead of
  retrying forever. A transient failure resets that streak. An ambiguous probe still
  blocks and is never dead-lettered. Dead-lettered effects take the same three resolve
  choices.

### Fixed

- Resolving an effect journaled before `closes_responsibility` and `inbox_event_id`
  existed still clears the escalation. A one-shot duty ends, a dead inbox event whose
  payload matches the intent is acknowledged, and a blocked recurring duty returns to
  active instead of ending.
- A revoked required grant dead-letters the effect and its inbox event. The grant read
  is the adapter the supervisor is dispatching for, not a name the effect object can
  substitute, and it shares the fenced transaction with that write. Nothing is probed
  or sent, including on recovery after `SIGKILL`. Re-granting does not send. `--retry`
  after the re-grant dispatches once under the same operation key. `--landed` and
  `--abandon` send nothing. A stale generation commits nothing. Restart does not
  restore the grant.

### Changed

- A webhook redirect (3xx) is ambiguous, not a refusal. The client still never follows
  it. The effect blocks, the same as an ambiguous probe, and is never dead-lettered.
  Only a non-transient 4xx (not 408, 425, or 429) counts toward refusal or dead letter.

## 0.4.0

The first versioned release. It covers everything on `main` through Phase 4.4B, plus
the hardening below.

### Added

- `stark` console command (`[project.scripts]`), the same CLI as `python stark.py`, and a
  wheel that carries it.
- `stark doctor`: a read only preflight of the host, the database, the GitHub token source,
  the inference endpoint, and the surface gateway. It creates no file, applies no schema,
  and prints no secret. `--offline` sends nothing; `--json` is machine readable.
- Top level `Makefile`: `check`, `critical`, `doctor`, `run`, `run-fake`, `demo`, `build`,
  and the StarkMac and Stark Pocket targets.
- `sims/webhook.py`: an effect adapter that delivers over real HTTP with an idempotency key
  and a fence header, and states the receiver's guarantees as an explicit contract. No
  shipped command registers it.
- Effect journal tests over HTTP (`tests/test_webhook_effect.py`): crash points A to D for
  four classes of receiver, `SIGKILL` after the 2xx and while the request is in flight, a
  receiver that is down at restart, and the two documented limits pinned as tests (a
  lagging lookup without deduplication duplicates; a receiver that ignores the fence
  cannot stop a stale owner).
- Seeded fuzz of the presence state machine (`tests/test_presence_fuzz.py`) and of the
  surface protocol on the wire with headless Mac, pad, and phone clients
  (`tests/test_gateway_fuzz.py`). Both replay from a seed, and the first includes seeded
  bugs it must find.
- Surface level inference failure tests (`tests/test_chat_failover.py`): 429, 5xx, and cut
  streams as visible waiting states that end in one reply; exhaustion and retry; a mid
  conversation switch from the local model to a cloud fallback and back; and the two cases
  where the fallback must not happen.

### Changed

- `EffectUnavailable`: a destination that cannot be reached is retryable, never ambiguous.
  The effect stays pending, its event stays unacknowledged with a retry time, and recovery
  continues with the rest of the agent's work.
- The root README now separates the deterministic kernel from the inference router and the
  companion, and states what is implemented, what is tested, and what is open.

### Fixed

- Restart no longer raises when a pending event's capability was revoked after the event
  was accepted. The event stays pending and unexecuted, and every other duty recovers.
  Before, one such event made every start fail until the grant was restored.

## Earlier milestones (untagged)

- **v0.3** inference router, steps 0 to 7: provider contract, inference journal, router with
  budgets and egress policy, OpenAI compatible HTTP provider, model lifecycle tracker,
  executor and daemon integration, live acceptance harness.
- **v0.2** persistent GitHub pull request monitoring, read only, across restarts.
- **v0.1** durable identity, fenced lease, checkpoint before effect journal, durable inbox,
  crash recovery by real subprocess kill.
