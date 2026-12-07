# Changelog

Versions follow the runtime's own milestones. The package version lives in
`prototype/pyproject.toml`.

## Unreleased

### Added

- Phase 4.5A, runtime half: Stark's feed on every surface and an attention budget
  (`architecture/stark-attention.md`). New surface commands `feed`, `feed_ack`,
  `feed_announce`, `attention_set`; a `feed` push; `feed` and `attention` in the
  snapshot; `stark attention`. An update interrupts at most once, only through the
  surface that holds presence, and never under quiet.
- Phase 4.5A, client half in StarkKit: `ClientState.feed` and `announcement`, the claim
  behind `GatewayClient.setInterruptible`, `NoticeMachine` for the spoken line,
  `ackFeed`, `setAttention`, `quiet(for:)`. The claim is off until an app turns it on.
- Phase 4.5A in StarkMac and Stark Pocket: Stark says a claimed update once on the
  device he is on; an unread badge on Stark and beside a bell; a list of unread updates
  with Mark All Read; Everything, Urgent only, Quiet, and a timed quiet. `starkctl`
  gained `updates`, `ack`, and `attention`. Not yet accepted by a person.
- `mac/scripts/demo.sh --only updates`: the acceptance run drives the real StarkMac
  through one update (said once, silent after a relaunch and under quiet, listed and
  read). CI's `swift` job runs it and keeps the app's snapshots.

### Changed

- A banner from `stark run --notify` stays silent while the mode is quiet.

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

- An editable install copied `stark.py` into site-packages, so the `stark` command kept
  running old code after an edit. The install now copies nothing.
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
