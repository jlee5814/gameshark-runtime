# GameShark Runtime: the Python implementation

A clean room runtime that proves an agent named Stark can lose his process, restart from
durable SQLite records, recover his responsibilities, and resume cross environment work
without silently losing commitments or duplicating externally observable effects.

This file follows the order the runtime was built in, and each section says what it
added. The kernel (v0.1) and the GitHub monitor (v0.2) are deterministic and use no
model. The inference router (v0.3) and the companion (v0.4) sit on top; the layer map and
the current status are in the [root README](../README.md). Sections written for an early
version describe that version: where one says no router or no HTTP provider exists yet,
a later section adds it.

Design sources: `../architecture/agent-supervisor.md`, `../architecture/continuity-invariants.md`.

## The question, answered by tests

> Can Stark lose his process, restart from durable records, recover his
> responsibilities, and resume cross environment work without silently losing
> commitments or duplicating externally observable effects?

Yes, under the mock destination assumptions documented below. The real subprocess kill
test (`test_real_subprocess_kill_then_recover`) sends `SIGKILL` to a child process after
it commits an external effect, then recovers in the parent from SQLite alone: same uuid,
one external comment, no duplicate.

## Architecture

```
          external events                         consequential effects
 Game sim ───────────────▶ ┌───────────────────────────┐ ───────────────▶ Game sim (own db, fenced)
 GitHub   ───────────────▶ │       AgentSupervisor      │ ───────────────▶ GitHub  (own db, fenced)
                           │  EventRouter (durable inbox)│
                           │  AdapterRegistry + GrantStore (durable authz)
                           │  EffectJournal (intent/outcome/reconcile)
                           │  ResponsibilityStore        │
                           │  LeaseManager (fenced owner) │
                           │  Identity (assign once)      │
                           └──────────────┬──────────────┘
                                          │ all writes guarded by lease generation
                                   runtime.db (SQLite, WAL, synchronous=FULL)
```

Durable truth lives only in SQLite. A supervisor instance is one process lifetime;
recovery is a pure function of the database.

## SQLite schema (runtime.db)

```sql
CREATE TABLE identity (agent_id TEXT PRIMARY KEY, uuid TEXT, created REAL);
CREATE TABLE lease (agent_id TEXT PRIMARY KEY, owner_token TEXT, generation INTEGER, expires_at REAL,
                     state TEXT);   -- held | draining | released
CREATE TABLE grants (agent_id TEXT, adapter TEXT, cap TEXT, granted INTEGER, updated REAL,
                     PRIMARY KEY (agent_id, adapter, cap));
CREATE TABLE responsibilities (id TEXT PRIMARY KEY, agent_id TEXT, kind TEXT, state TEXT,
                     payload TEXT, checkpoint TEXT, created REAL, updated REAL);
CREATE TABLE events (event_id TEXT PRIMARY KEY, adapter TEXT, type TEXT, payload TEXT,
                     status TEXT, delivered_count INTEGER, created REAL);
CREATE TABLE effects (key TEXT PRIMARY KEY, agent_id TEXT, generation INTEGER, status TEXT,
                     external_id TEXT, intent TEXT, created REAL, updated REAL,
                     refusal_count INTEGER NOT NULL DEFAULT 0,  -- consecutive refusals
                     resolution TEXT,          -- landed | retry | abandon, else NULL
                     resolved_by TEXT,         -- lease owner that committed the resolution
                     resolved_at REAL,
                     resolution_note TEXT);
-- status: pending | done | blocked | dead_letter | abandoned
-- refusal_count and the resolution columns are added by the same in-place migration as
-- the other late columns, so an existing database gains them without losing rows.
```

Each remote (`game.db`, `github.db`) keeps its own `moves`/`comments` plus a `fences`
ledger storing the highest fence accepted per operation.

## State machines

Agent:

```
cold --load identity--> claimed --acquire fenced lease--> active
active --reconcile effects + replay inbox--> running
running --consequential action--> effecting --journal outcome--> running
running --SIGTERM--> draining --in flight work done--> released
draining --drain deadline--> cancelled at a safe boundary --> released
running | draining --crash--> (discard) --> cold (restart)
```

Responsibility:

```
pending --activate--> active --complete--> done
active --unreconcilable outcome--> blocked (escalation)
```

Effect (journal row):

```
(none) --intent--> pending --outcome--> done
pending --probe UNKNOWN--> blocked
pending --definitive refusal, or N consecutive refusals--> dead_letter
pending --required grant revoked--> dead_letter          (no probe, no send)
(none) --inbox event whose required grant is revoked--> dead_letter
blocked | dead_letter --resolve --landed--> done         (no external call)
blocked | dead_letter --resolve --retry--> pending       (the next reconcile dispatches)
blocked | dead_letter --resolve --abandon--> abandoned   (never dispatched)
```

N defaults to 3 (`AgentSupervisor(refusal_limit=...)`). A definitive refusal dead-letters
on the first rejection. A revoked required grant uses the same `dead_letter` row, so
`stark effects list` and `stark effects resolve` are the operator surface. There is no
second queue. The journal reads `grants` for the adapter the supervisor is
dispatching: the one that owns the emit, or, on recovery, the adapter named by the
durable intent. A name on the effect object does not select another adapter's grant.
That read shares the fenced transaction that inserts or updates the row. The
transaction does not probe and does not send. `refusal_count` is
not incremented. The inbox event moves from `pending` to `dead` in that same transaction,
and the duty the effect owns is blocked.

A grant that is already restored when that transaction reads is effective: the row is
not dead-lettered, and a pending effect is dispatched. The in-memory capability set from
startup is not the authority. A grant restored after the commit does not reopen the row
and does not send. `Supervisor.grant` is that restore. Restart calls `ensure_granted`,
which does not undo a revocation.

The read is the last local gate. A revocation that commits only after a read that found
the grant effective is not pulled back from the call that read already authorized. A
revocation dead letter also does not probe, so a delivery that landed before the revoke
and was not yet journaled done stays unadopted until the operator re-grants and
`--retry`s. That path probes before it sends, and the destination's dedup still applies.

`--retry` only arms the row: the same operation key is dispatched later by the
checkpoint-before-effect path. The inbox event stays dead across `--retry`, so a process
that does not host the adapter cannot replay it; the owner that does hosts it reconciles
the pending row. That dispatch reads the grant again, in the transaction that would
dead-letter. If the grant is still revoked, the row returns to `dead_letter` and nothing
is sent. If it was restored, the row is delivered once. `--landed` and `--abandon` send
nothing. A duty the effect owns ends with it (`done`). The intent says so with
`closes_responsibility`, and an older intent that
omits the flag still owns a one-shot duty (`pr-review`, `webhook-delivery`, `assistant`).
A recurring duty does not end. If that duty was blocked on this effect and no other
blocked effect names it, the resolution returns the duty to `active`. An older intent
also omits the inbox id: `--landed`, and the done-write after `--retry`, acknowledges the
dead event of that adapter whose payload is carried on the intent.

The choice, the lease owner (`resolved_by`), the time, and the note commit in the same
fenced transaction as the status change. A stale generation commits nothing. Repeating
the choice while that outcome still stands is a no-op (the first note is kept). A
different choice then is refused. Resolving a row that is not `blocked` or `dead_letter`
is refused. A later block or dead letter is a new episode and can be resolved again.

## Crash recovery sequence (the C case: crash after remote, before local journal)

```
supervisor1        effect journal        GitHub (remote)        supervisor2 (restart)
    |  submit pr        |                      |                       |
    |------------------>| write intent=pending |                       |
    |                   |--------------------->| post_comment(fence=1) |
    |                   |                      |  comment stored (1)   |
    |     *** SIGKILL before writing done ***  |                       |
    |                   |                      |                       |
    |                   |                      |   recover(): probe    |
    |                   |                      |<----------------------| probe(op_key)
    |                   |                      |   FOUND(op_key)------->|
    |                   |                      |                       | write done, no re-post
    result: exactly one comment, effect done, no duplicate
```

## Invariant to test coverage

| Invariant (continuity-invariants.md) | Tests |
|---|---|
| I1 identity stability | `test_i1_identity_stable_across_restart`, `test_i_model_replacement_keeps_identity`, `test_real_subprocess_kill_then_recover` |
| I2 single owner | `test_i2_single_owner`, `test_f_two_concurrent_supervisors` |
| I3 checkpoint before effect | `test_i3_checkpoint_before_effect`, `test_b_crash_after_intent_before_dispatch` |
| I4 idempotent effect | `test_i4_idempotent_effect`, `test_c_crash_after_remote_before_journal`, `test_delayed_remote_visibility` |
| I5 at least once plus dedup | `test_i5_inbox_replay_and_dedup`, `test_a_crash_before_intent`, `test_d_crash_after_journal_done` |
| I6 authorization never widens, revocation durable | `test_i6_authorization_durable`, `test_authorization_revocation_survives_restart` |
| I7 outcome completeness | `test_i7_outcome_completeness` |
| escalation on ambiguity (I4 refinement) | `test_h_ambiguous_blocks_and_escalates` |
| fencing on durable writes | `test_g_stale_worker_cannot_commit` |
| destination side fencing | `test_stale_external_effect_rejected_by_destination` |
| operator resolve landed, with no external call | `test_resolve_landed_acks_without_an_external_call` |
| operator resolve abandon is terminal | `test_resolve_abandon_is_terminal_and_never_dispatches` |
| operator resolve retry lands once on a deduping receiver | `test_resolve_retry_of_a_dead_letter_dispatches_once` |
| resolve repeat is a no-op; conflict and non-blocked are refused | `test_resolve_retry_of_a_dead_letter_dispatches_once`, `test_resolve_of_a_non_blocked_effect_is_refused`, `test_resolve_landed_acks_without_an_external_call` |
| stale lease generation resolve commits nothing | `test_stale_generation_resolve_commits_nothing` |
| dead letter after N consecutive refusals | `test_dead_letter_after_n_consecutive_refusals` |
| definitive refusal dead-letters on the first rejection | `test_definitive_refusal_dead_letters_on_the_first_rejection` |
| ambiguous outcome blocks, never dead-letters | `test_ambiguous_outcome_blocks_rather_than_dead_letters` |
| a redirect blocks, is never followed, and never dead-letters | `test_a_redirect_blocks_and_is_never_followed`, `test_consecutive_redirects_never_dead_letter` |
| SIGKILL mid-resolve is the old row or the new row, and landed/abandon send nothing | `test_sigkill_during_resolve_keeps_old_or_new_and_sends_nothing` |
| SIGKILL after retry, before dispatch; restart dispatches once | `test_sigkill_after_retry_dispatches_exactly_once` |
| a legacy blocked effect still clears its duty and its dead inbox event | `test_a_legacy_blocked_effect_still_clears_its_escalation`, `test_a_legacy_retry_still_closes_the_duty_when_it_lands` |
| a legacy recurring duty is not ended by resolving one effect | `test_resolving_a_legacy_recurring_duty_does_not_end_it` |
| a retry while the grant is still revoked dead-letters and does not dispatch | `test_retry_after_a_revoked_grant_does_not_dispatch` |
| revoked inbox event and pending effect become dead_letter | `test_revoked_inbox_event_and_pending_effect_dead_letter` |
| a revoked row is never dispatched | `test_a_revoked_row_is_never_dispatched` |
| a revoked emitter cannot borrow another adapter's grant | `test_a_revoked_emitter_cannot_borrow_another_adapters_grant` |
| re-grant then --retry lands once; --landed and --abandon send nothing | `test_regrant_then_retry_dispatches_once` |
| restore before the revocation check dispatches once; restore after does not | `test_restore_before_the_revocation_check_dispatches_once` |
| stale generation commits nothing for a revoked effect | `test_stale_generation_commits_nothing_for_a_revoked_effect` |
| SIGKILL between revoke detection and the dead-letter commit | `test_sigkill_between_revoke_detection_and_commit` |
| SIGKILL after re-grant and --retry, before dispatch; restart dispatches once | `test_sigkill_after_regrant_and_retry_dispatches_once` |

## Acceptance criteria to test

| Criterion | Test |
|---|---|
| Stark uuid stable after full restart | I1 tests + subprocess kill |
| Both standing responsibilities survive | `test_e_two_outstanding_responsibilities` |
| Safe operations resume automatically | A, B, C, E |
| Confirmed completed operations not duplicated | C, D, delayed visibility, subprocess |
| Ambiguous operations blocked and escalated | H |
| Stale worker cannot commit local state | G |
| Revoked permissions stay revoked | I6, revocation test |
| Model replacement keeps identity | I |

## Proven vs unproven

| Property | Proven here | Assumption it rests on | Unproven for real apps |
|---|---|---|---|
| Local state exactly once | Yes, fencing on every durable write | single SQLite writer, atomic `BEGIN IMMEDIATE` | multi host needs a real lease service |
| External effect exactly once (consequence) | Yes, in the mock and over HTTP against a loopback receiver | destination deduplicates by operation id OR a lookup that reads its own writes | a real API may lack both; then the runtime blocks instead of guessing ([boundary](#effects-over-http-the-failure-boundary)) |
| Stale worker produces no external effect | Yes, in the mock and over HTTP | destination enforces a fence per operation | a real API that ignores fences cannot give this; pinned by a test |
| Ambiguous outcome never guessed | Yes | probe can return an explicit UNKNOWN | a real API may hide ambiguity behind a timeout |
| Identity and authorization survive restart | Yes | durable SQLite | key custody and secret rotation out of scope |

Key correctness point (review issue 3): local fencing stops a stale worker from
committing **local** state, but a stale worker that already dispatched an external
action cannot be stopped by local fencing. Preventing the stale **external** effect
requires the destination to enforce the fence. `test_stale_external_effect_rejected_by_destination`
demonstrates the destination rejecting an old fence; without that destination guarantee,
the property does not hold.

## Known limitations

- Single host, single SQLite file. No distributed consensus; the lease is local.
- Determinism by design: the kernel uses no model, and tests use no network beyond
  loopback fixtures and, apart from the wire level tests that run on real time, no clock
  beyond an injectable one. v0.2 adds an opt in live GitHub transport; v0.3 adds model
  calls, whose control path stays deterministic.
- A `github.read` revocation pauses the monitor: polling stops and the responsibility
  stays active. It is not an effect dead letter. An effect whose own required grant is
  revoked does dead-letter, and the operator resolves that row with
  `stark effects resolve`.
- A transient destination failure (connection never opened, timeout, reset, 408, 425,
  429, 5xx) retries and never dead-letters, however long it lasts. An ambiguous probe
  still blocks and is never turned into a refusal or a dead letter.
- `git diff` style module hot swap and multi agent ownership are future work.

## Reproduce

```sh
cd prototype                     # uv creates the environment on first use
uv run pytest -v                 # the full suite: kernel, monitor, router, companion
uv run python demo.py            # v0.1 narrated Stark run with a real SIGKILL
uv run python demo_v2.py         # v0.2 PR monitoring across a real SIGKILL and a revoke
uv run python companion.py <runtime_db>   # render the companion feed for a run
uv run python stark.py --help    # the persistent companion CLI (see v0.2 below)

# v0.2 critical tests
uv run pytest -v tests/test_daemon.py::test_responsibility_survives_sigkill_without_second_prompt
uv run pytest -v tests/test_github_monitor.py::test_review_with_lower_id_than_prior_comment_is_not_lost
uv run pytest -v tests/test_github_monitor.py::test_github_auth_revoked_blocks_notifies_once_and_resumes_explicitly
uv run pytest -v tests/test_github_rest.py

# lease fencing: stale owner exits and commits nothing
uv run pytest -v tests/test_lease_fencing.py
uv run pytest -v tests/test_takeover.py

# graceful draining and fenced handoff
uv run pytest -v tests/test_lifecycle.py
uv run pytest -v tests/test_drain.py

# inference journal: crash points E1 to E4, fencing, races
uv run pytest -v tests/test_inference_journal.py

# inference router: policy, budgets, slots, failover, 1,000 call soak
uv run pytest -v tests/test_inference_router.py
uv run python bench/router_overhead.py

# OpenAI compatible provider: SSE, usage, cancellation, locality, redaction, E1 to E4
uv run pytest -v tests/test_openai_compat.py
uv run python bench/openai_compat.py

# model lifecycle tracker: lazy readiness, crash versus failure, cooldown, replacement
uv run pytest -v tests/test_model_tracker.py

# inference executor and daemon: deferred events, bounds, fencing, SIGKILL, SIGTERM
uv run pytest -v tests/test_inference_executor.py tests/test_daemon_inference.py -s

# live acceptance harness (deterministic); the live run itself is opt in, see step 7
uv run pytest -v tests/test_live_harness.py

# the effect journal over real HTTP: receiver classes, SIGKILL after the 2xx and mid request
uv run pytest -v tests/test_webhook_effect.py

# seeded fuzz of the handoff state machine, and of the surface protocol on the wire
uv run pytest -v tests/test_presence_fuzz.py tests/test_gateway_fuzz.py
GAMESHARK_FUZZ_SEEDS=0-499 GAMESHARK_FUZZ_STEPS=1000 uv run pytest -q tests/test_presence_fuzz.py

# replies at the surface under 429, 5xx, cut streams, and a local to cloud switch
uv run pytest -v tests/test_chat_failover.py

# the read only preflight
uv run stark doctor

# individual critical tests
uv run pytest -v tests/test_recovery.py::test_real_subprocess_kill_then_recover
uv run pytest -v tests/test_recovery.py::test_c_crash_after_remote_before_journal
uv run pytest -v tests/test_recovery.py::test_h_ambiguous_blocks_and_escalates
uv run pytest -v tests/test_recovery.py::test_g_stale_worker_cannot_commit
uv run pytest -v tests/test_recovery.py::test_stale_external_effect_rejected_by_destination
uv run pytest -v tests/test_recovery.py::test_authorization_revocation_survives_restart
```

## v0.2: persistent real GitHub responsibility

Stark accepts a durable `monitor_pull_request` responsibility with one prompt and keeps it
against real GitHub across process kills, restarts, offline periods, rate limits, and
token revocation, with no further prompts. Read only, deterministic, no LLM. Full design,
failure matrix, and limitations: [`../architecture/github-monitor.md`](../architecture/github-monitor.md).

### Use it

```sh
uv run python stark.py watch jlee5814/gameshark-runtime#1   # the one prompt
uv run python stark.py run --interval 60 --notify           # serve; restart freely
uv run python stark.py status                               # uuid, lease, duties, backoff
uv run python stark.py feed                                 # unread updates
uv run python stark.py ack --all
uv run python stark.py resume jlee5814/gameshark-runtime#1  # after fixing a refused token
```

Token: `GITHUB_TOKEN`, else `gh auth token`. Prefer a fine grained, read only token
(Pull requests, Checks, Metadata). State: `~/.gameshark/runtime.db` (`--db` overrides).
`watch` treats activity older than the watch as history; `--backfill` delivers it.

### Components

| Layer | Module | Owns |
|---|---|---|
| identity, ownership | `gameshark/identity.py`, `lease.py` (v0.1, unchanged) | uuid, fenced generation |
| durable responsibilities | `gameshark/responsibilities.py` (unchanged) | active, blocked, done |
| execution worker | `gameshark/worker.py`, `stark.py` | scheduling, lease renewal, operator requests, host lock |
| environment adapter | `sims/github_monitor.py` | seen set, backoff, audit, notification effects |
| transport | `gameshark/github_client.py` | GET only REST, tail first pagination, ETags, typed errors |
| pure logic | `gameshark/github_events.py`, `classify.py` | logical event ids, relevance |
| companion | `companion.py` | feed, unread state, banner hook |

### What changed from the first v0.2 scaffold

| Gap | Fix |
|---|---|
| nothing ran between prompts | `stark run` daemon resumes every active responsibility at start |
| one integer cursor across review ids and comment ids hid reviews | per stream logical ids and a durable seen set |
| no CI, no inline comments | check runs on the head commit, pull request review comments |
| README claimed pagination the code lacked | Link pagination; ETags only for single page streams |
| pagination stopped after 20 pages and never reached newer reviews (#4) | tail first walk that stops at a fully seen page, durable backfill cursor, one warning per truncation episode |
| 401 or 403 crashed the poll; client slept in place | typed errors, durable backoff, blocked responsibility with one notice |
| every comment counted as noise | self, bot, acknowledgement, and inline rollup rules |

### Failure handling

| Condition | Behavior | Survives restart |
|---|---|---|
| 5xx, timeout, DNS, refused | backoff 30 s doubling to 15 min, no notice | yes, `next_poll_at` |
| primary or secondary rate limit | wait until reset or `retry-after`; notice once if over 15 min | yes |
| 401, 403 without rate limit, 404 | responsibility blocked, one notice per episode, no polling | yes, until `resume` |
| checks forbidden for the token | reviews and comments continue; status reports CI unavailable | yes |
| offline for hours | next poll replays everything unseen; one catch up notice over 1 h | yes |
| PR merged or closed | notice, responsibility done, polling stops | yes |
| local `github.read` revoked | polling stops, responsibility intact | yes |

### Live soak (2026-10-14, real GitHub, GET only)

Stark watched this repository's PR #1 with the gh token:

1. `watch jlee5814/gameshark-runtime#1 --backfill`, then `run --interval 5`.
2. First poll found a `chatgpt-codex-connector[bot]` review summary comment:
   audited `bot`, not delivered.
3. The daemon received SIGKILL while the PR's CI run was pending. `status` showed
   `daemon not running` and the lease still held until TTL.
4. CI completed on GitHub while Stark was dead.
5. `run` again with no other command: same uuid `443db68b...`, same lease generation,
   `resuming 1 responsibilities`, the CI result detected on the first tick and audited
   `ci`, `CI test concluded success`, not delivered.
6. Totals: 2 inbox events, both acknowledged, 0 notifications, 0 duplicates. SIGTERM
   stopped the daemon cleanly.

### Live actionable event soak (2026-10-14, real GitHub)

A deliberately failing test on throwaway draft PR #2 produced a real failing check run.
The full chain ran: GitHub event, poller, classifier, durable notification, companion
feed, acknowledgment.

| Step | Action | Observed |
|---|---|---|
| a | `watch jlee5814/gameshark-runtime#2`, `run` | responsibility active, feed empty |
| b | SIGKILL while CI pending | daemon not running, lease held |
| c | CI fails on GitHub while Stark is dead | check run 116009057415, `failure` |
| d | bare `run` restart | first tick: audit `ci_failure` relevant, effect `done`, inbox event acked once, feed row 1 `[ci_failure] test failure` with the run URL |
| e | SIGKILL before ack, restart, six polls | same single unread row 1, one notification, inbox delivered_count 1 |
| f | `ack 1`, SIGKILL, restart, six polls | `feed` empty, `feed --all` shows row 1 read, still one notification |
| g | close PR #2 without merging | `[pr_state] pull request closed`, responsibility `done`, the closing comment audited `self` |
| h | SIGTERM | clean stop, lease released |

Identity `04e6103f...` and lease generation 2 held across all four process lifetimes.
PR #2 is closed unmerged and its branch deleted. The automated twin of this run is
`test_daemon.py::test_actionable_event_survives_restarts_until_acked`.

### Guarantees against real GitHub

| Property | Holds? | Basis |
|---|---|---|
| no write to GitHub | yes | GET only primitive; tested on the wire and in source |
| duty survives restart with no prompt | yes | responsibilities drive polling; subprocess SIGKILL test and live soak |
| no duplicate notification | yes | inbox dedup by logical id, journal plus `op_key` dedup |
| no missed review, comment, or check run | yes for reviews and comments at any length; check runs up to 2,000 per commit, with a warning past that | seen set over paginated lists, no id order assumption; tail first pagination with a durable backfill cursor; a capped read enters the feed as a system warning |
| backoff and blocks survive restart | yes | durable `next_poll_at`, `status`, `episode` |
| timeliness | no | polling interval plus GitHub eventual consistency |

Unproven: legacy commit statuses, check runs on superseded commits, multi host
ownership (lease takeover is tested between owner processes on one host), and long soak behavior beyond the session above.

## Graceful drain and handoff

Implements the `draining` lease state from `../architecture/bionic-to-gameshark.md`
(change 1) and step 0 of `../architecture/inference-router.md`. No router or provider code.

| Step | Mechanism |
|---|---|
| Freeze | SIGTERM sets `stop`; the heartbeat moves the lease and the lifecycle to `draining`. `submit` raises `Draining` before anything persists; no new tick, control request, or poll target starts |
| Drain | in flight work finishes under the still valid generation while a heartbeat thread, on its own SQLite connection, keeps renewing every TTL/3 |
| Cancel | at `--drain-deadline` (default 10 s) a cancel token stops work at the next safe boundary: before an event dispatches, between poll targets, before a detected event is submitted. Never between an effect's intent and outcome. Exit 5 |
| Abort | 2 s past the deadline, non cooperative work (a hung GET) loses: the heartbeat releases the lease and ends the process. Exit 6 |
| Release | `release` sets `released`, clears the owner, and keeps the generation |
| Fence | `guard_in_txn` rejects a missing lease row, a stale generation, a released lease, and an expired lease, so the old generation commits nothing even before a successor appears. A successor acquires generation + 1 only after release or expiry; a live draining lease refuses it |
| Resume | unchanged v0.1 recovery: pending effects reconcile by probe, pending events replay, unseen activity is detected again; `op_key` and effect keys absorb repeats |

Exit codes of `stark run`: 0 drained, 3 another owner, 4 lost ownership, 5 drain
cancelled at the deadline, 6 drain aborted at the grace limit.

Expiry: `guard_in_txn` rejects any write once `expires_at <= clock.now()`, read inside
the write's own `BEGIN IMMEDIATE` transaction, so an expired owner commits nothing even
when no successor has acquired. `renew` refuses an expired lease too, so the owner learns of
the loss at its next heartbeat or write and exits 4. A late completion (an effect whose
remote call outlived the lease) raises `FencedError` at its outcome checkpoint: the effect
stays `pending` and its event unacknowledged, and the successor reconciles it by probe.

The guarantee holds at the guard instant. SQLite holds the write lock from `BEGIN
IMMEDIATE` to `COMMIT`, so no acquire, renew, or release interleaves: a write whose guard
passed commits before any successor's acquire even if the clock crosses `expires_at` in
between, and that acquire then bumps the generation. Covered by
`tests/test_expired_lease.py`.

## Inference provider contracts (v0.3 step 1)

Implements step 1 of `../architecture/inference-router.md`. Contracts and a fake only: no
HTTP transport, journal, router, or model loading, and no change to existing runtime paths.

| Module | Contents |
|---|---|
| `gameshark/inference/types.py` | frozen `Capabilities`, `Message`, `ProviderRequest` (stable `call_id`, `attempt`, full context, monotonic deadline, required capabilities, privacy), `Chunk`, `ProviderResult` with `Usage`, `Health`, and the typed error taxonomy |
| `gameshark/inference/provider.py` | `Provider` and `ProviderCall` protocols, `complete()` |
| `gameshark/inference/fake.py` | `FakeProvider`: deterministic text, scripted delays, faults at chosen chunk indices, cancellation, deadlines, configurable capabilities and health, invocation counts |

Completion is request scoped. `generate` returns a `ProviderCall` that owns its chunks,
usage, and terminal error; the provider holds no result slot, so concurrent calls cannot
cross. Cancellation reuses `lifecycle.CancelToken`; `ProviderCancelled` subclasses the
existing `Cancelled`, so drain code catches it unchanged.

## Inference journal (v0.3 step 2)

Implements step 2 of `../architecture/inference-router.md`: five new tables
(`conversations`, `messages`, `inference_calls`, `budget_ledger`, `agent_budgets`) and
`gameshark/inference/journal.py`. Still no HTTP transport, router, executor, or model
lifecycle; `FakeProvider` stays free of SQLite.

Each attempt costs two fenced writes, the effect journal's shape:

1. **Reserve** bumps `inference_calls.attempts` and inserts a `budget_ledger` row
   `reserved` before the provider sees a byte. The request comes from `messages` rows with
   `seq < base_seq`, never from the caller, so no provider ever supplies identity or history.
2. **Commit** inserts the assistant message at `seq = base_seq`, advances `next_seq`, marks
   the call `done`, and settles the ledger to actual usage, all in one `BEGIN IMMEDIATE`
   transaction guarded by `guard_in_txn`.

Before commit, `collect` checks every chunk and the result against the reservation's
`call_id` and attempt, with contiguous indices and text equal to the joined chunks;
any mismatch raises `ResultMismatch` and writes nothing. Commit fails closed on a stale,
released, or expired lease (`FencedError`), a superseded attempt (`StaleAttempt`), an
operator cancelled call (`CallCancelled`), or a moved conversation (`ContextConflict`). A
call already `done` returns its committed message. Attempts cap at 3 across restarts
(`AttemptsExhausted`); a refusal from `generate`, which does no I/O, undoes its
reservation, so it consumes no attempt and no budget.

Crash recovery, by crash point (`crash_at` label, or SIGKILL in `tests/inference_worker.py`):

| Point | Durable state at death | Recovery |
|---|---|---|
| E1 `E1_before_reserve` | event pending; no call row | replay reserves attempt 1 and commits it; ledger `settled` |
| E2 `E2_after_reserve` | attempt 1 `reserved`; provider never called | `settle_abandoned` marks attempt 1 `lost` at full reservation; replay runs attempt 2 |
| E3 `E3_after_provider` | attempt 1 `reserved`; answer only in memory | same as E2; the provider ran twice and a rerun may produce different text |
| E4 `E4_after_commit` | call `done`, message committed; event pending | replay finds `done` and returns the committed message with zero provider calls; the effect posts once |

Recovery settles abandoned reservations and nothing else. It never dispatches a call: the
owning event or responsibility replays and reissues the same `call_id`. Same owner
restarts on a live lease keep their generation, so recovery charges every `reserved` row
this incarnation does not hold; the commit's attempt and ledger checks then stop a same
generation zombie as well. An effect whose intent cites a `call_id` is refused
(`UncommittedOutput`) until that call is `done`, so model output reaches a consequential
action only through a committed message and the effect journal.

Not guaranteed: exactly once provider execution, exactly once billing, or identical text
after a rerun. Budget admission arrives with the router (step 3).

## Inference router (v0.3 step 3)

Implements step 3 of `../architecture/inference-router.md` on `FakeProvider` only: no HTTP
provider, worker executor, or model lifecycle. No schema change; the journal gains
optional arguments whose defaults keep E1 to E4 unchanged.

| Module | Contents |
|---|---|
| `gameshark/inference/router.py` | `InferenceRouter` (select, admit, dispatch, fail over, commit), `ProviderConfig`, `TokenBound`, `RouterPolicy`, `ProviderHealth`, `RouteResult`, `Overrun` |
| `gameshark/inference/scheduler.py` | `Scheduler`: slots per provider, bounded FIFO queues with direct handoff, per agent and per conversation limits, `Overloaded(retry_after)` |
| `gameshark/inference/budget.py` | fixed aligned windows; `admit_budget` runs inside the reserve transaction |

Selection runs four filters in order and refuses with a typed error when one empties the
set: capability (features, the `allowed` model constraint, prompt bound plus `max_tokens`
within the context window), policy (`LOCAL_ONLY` and the durable grant
`inference.cloud` gate cloud; a paid provider without a trusted token bound under a budget
needs `inference.cloud.soft_budget`), ordering (configured preference, then local first,
then cheapest cloud), and health (rate limit circuits, auth blocks, providers reporting
down).

Admission takes a slot first, then reserves. The reservation transaction rechecks the
cloud grant and checks every configured window against settled, lost, and still reserved
spend before it inserts the ledger row, so concurrent admissions on any connection
serialize on the SQLite write lock. A refusal rolls back: no attempt and no budget
consumed. `EgressDenied`, `BudgetExceeded`, and `BudgetUnenforceable` end the walk at
once, so a policy denial never becomes cloud fallback.

| Failure | Router action |
|---|---|
| retryable after dispatch (`ModelCrashed`, `StreamInterrupted`, `Timeout`, `RateLimited`, `ProviderUnavailable`, `ResultMismatch`) | attempt settles `lost` at full reservation; next distinct candidate; `RateLimited` opens a circuit for `retry_after` |
| `ProviderCancelled`, durable `CallCancelled` | terminal; no fallback |
| `AuthFailed` | terminal; attempt charged; `error_kind` records provider and config fingerprint; replay refused until the fingerprint changes |
| `CapabilityUnsupported` or `ContextTooLong` from `generate` | reservation undone; next candidate |
| other terminal | raised as is |

A committed answer records its provider and `degraded = 1` when it came from a fallback.

Token accounting. `estimate_tokens` counts whitespace words and bounds no real tokenizer.
Each provider declares a `TokenBound`: `TRUSTED_BYTES` reserves UTF 8 bytes plus template
overhead, a true upper bound only for byte level tokenizers, which the operator asserts;
`ESTIMATE` reserves the whitespace count and makes the budget soft. Actual usage always
settles unmodified, never truncated to the reservation, and an attempt above its
reservation returns an `Overrun` and appears in `InferenceJournal.overruns()`. A trusted
provider that overruns is demoted to `ESTIMATE` for the process.

## OpenAI compatible provider (v0.3 step 4)

Implements step 4 of `../architecture/inference-router.md`: `OpenAICompatProvider` in
`gameshark/inference/openai_compat.py`, stdlib `http.client` only. It reaches externally
managed SGLang, `mlx_lm.server`, the LM Studio and Bionic local server, and compatible
cloud APIs through `GET {base}/models` (health) and streaming
`POST {base}/chat/completions`. The base URL follows the OpenAI SDK convention and ends in
`/v1`. No engine spawning, lifecycle tracker, or worker executor yet.

```python
OpenAICompatProvider("sglang", "http://127.0.0.1:30000/v1", "qwen", 32768, max_concurrency=8)
OpenAICompatProvider("mlx", "http://127.0.0.1:8080/v1", "mlx-model", 8192)
OpenAICompatProvider("cloud", "https://api.example.com/v1", "model", 128000,
                     api_key=os.environ["API_KEY"], price_in_micros=150, price_out_micros=600)
```

| Concern | Behavior |
|---|---|
| Dispatch | `generate` validates and returns a call; no I/O. Connect and POST happen on first iteration. One connection per call, never pooled |
| Context | every request carries the full message list from the journal; no server side session is used |
| SSE | incremental decoder: reads split anywhere (inside UTF 8 sequences, between CR and LF), CRLF, LF, or CR line ends, comments and keepalives, multi line data, `[DONE]`; 1 MiB line and 8 MiB response caps |
| Locality | derived from the URL: only a loopback IP literal is local; `localhost` is refused; every other host is cloud and must use HTTPS. No locality argument exists |
| Egress | cloud locality puts the provider behind the router's durable `inference.cloud` grant; the provider also refuses a `LOCAL_ONLY` request before dispatch |
| Transport | redirects never followed; proxy environment variables never read; TLS verified with the default context |
| Secrets | the key appears only in the live Authorization header; error bodies, health details, and `repr` are scrubbed; `config_fingerprint` hashes it for `ProviderConfig.fingerprint` |
| Capabilities | no tools, JSON mode, or vision advertised; `needs` and tool role messages are refused before dispatch |

| Transport condition | Error |
|---|---|
| connection refused, DNS or TLS failure, reset before a response | `ProviderUnavailable` |
| past the deadline (any blocking step), 408 | `Timeout` |
| no bytes within `read_idle_s` before the deadline | `StreamInterrupted` |
| 401, 403 | `AuthFailed` |
| 429 | `RateLimited(retry_after)` from `Retry-After` (seconds or HTTP date) or `retry-after-ms`, else 5 s, capped at 300 s |
| 5xx, 3xx (redirect refused), stream error object | `ProviderUnavailable` |
| other 4xx, unrequested tool calls | `InvalidRequest` |
| wrong content type, malformed event, unknown finish reason, EOF or reset before `[DONE]`, `[DONE]` without a finish reason | `StreamInterrupted` |
| cancellation (wins over the deadline) | `ProviderCancelled` |

Cancellation and deadlines act inside network reads. Every blocking step (connect,
response headers, each read) waits at most `min(deadline - now, read_idle_s)`, and
`CancelToken.cancel` shuts the socket down from the cancelling thread, which wakes a
blocked read at once. The call keeps its own socket reference because `http.client` drops
`conn.sock` once a close delimited response begins. Partial text never reaches a result.

Missing usage. The request asks for a final usage chunk (`stream_options.include_usage`,
off with `stream_usage=False`). When none arrives, or its counts are not non negative
integers, the result carries `usage=None`; nothing is estimated. The answer still commits,
and the journal settles the ledger row `unmetered`: token columns stay NULL and
`cost_micros` equals `reserved_micros`, so `spend()` charges the full reservation, never
zero. `RouteResult.metered` is False and no `Overrun` is computed. The charge is an upper
bound only under a `TRUSTED_BYTES` bound (the server receives `max_tokens`); under
`ESTIMATE` the budget stays soft and the existing `BudgetUnenforceable` gate still applies
to paid providers.

## Model lifecycle tracker (v0.3 step 5)

Implements step 5 of `../architecture/inference-router.md`: `ModelTracker` in
`gameshark/inference/tracker.py`. It makes availability, crash, recovery, and replacement
explicit for externally managed servers. GameShark never starts, kills, restarts, or
unloads an SGLang, MLX, or LM Studio process: loading is a readiness check and unloading
only stops routing. The tracker is opt in (`InferenceRouter(..., tracker=...)`); without
one the router behaves exactly as in step 4. Step 6 makes it mandatory on the async path.

Everything here lives in memory. A restart builds every configured model at `discovered`;
identity, conversations, messages, responsibilities, and the ledger stay in SQLite, which
the tracker never reads or writes.

| State | Meaning | Leaves for |
|---|---|---|
| `discovered` | configured, never probed by this process | `loading` on first demand |
| `loading` | a load plan is probing the endpoint | `ready`, next plan (`loading`), `failed` |
| `ready` | probe passed; no token served on this incarnation yet | `executing`, `crashed`, `unloaded` |
| `executing` | at least one admitted call | `idle`, or `ready` if no token streamed |
| `idle` | served a token, none in flight | `executing`, `crashed`, `unloaded` |
| `unloading` | replacement requested; admits nothing; in flight calls drain | `unloaded` |
| `unloaded` | drained (retired by a replacement) or evicted externally | `loading` on demand |
| `crashed` | a probe found the endpoint gone after it served | `loading` on demand, new incarnation |
| `failed` | three plans failed, or the crash cycle bound was hit | `discovered` after the cooldown |

Readiness has three levels, and the tracker never treats one as another:

| Level | Evidence | What it proves |
|---|---|---|
| Endpoint ready | `GET /v1/models` answers 200 | the server process accepts HTTP |
| Model available | the configured model id appears in that list | the server routes the name. LM Studio with JIT lists downloaded models that are not loaded, and `mlx_lm.server` loads on first request |
| GPU resident | a call on this incarnation streamed its first chunk | weights served a token. The OpenAI API exposes no residency query, so this is the only evidence; the tracker records it as `Readiness.RESIDENT` and never assumes it from a probe |

Lazy readiness. The first demand starts one load job per model (single flight); every
concurrent caller waits on it, bounded by `load_wait_s` and woken at once by its own
cancel token. A load cycle runs at most three plans, each materially different; a policy
that repeats a plan, or lists more than three, is refused at construction.

| Plan | Probe timeout | Delay | Accepts |
|---|---|---|---|
| `probe` | 1 s | none | model listed |
| `patient` | 10 s | 2 s | model listed (SGLang still loading weights) |
| `endpoint_only` | 10 s | 2 s | endpoint up, model unlisted (LM Studio JIT loads on the first request) |

After the third failure the model is `failed` for `cooldown_s` (300 s): routing skips it,
admission raises `ModelUnavailable(retry_after)` with no probe, and nothing reaches the
ledger. A `ready` or `idle` model unused for `verify_ttl_s` (30 s) is probed again on
demand: endpoint gone means `crashed`; model no longer listed means `unloaded` (LM Studio
auto evict), and the same demand reloads it.

Crash versus request failure. The tracker never calls a model crashed because a request
failed.

| Call outcome | Tracker action |
|---|---|
| `Timeout`, `RateLimited`, `InvalidRequest`, `AuthFailed`, `ResultMismatch` | request failure counted; state unchanged; no probe |
| `ProviderCancelled` (operator) | nothing |
| `ProviderUnavailable`, `StreamInterrupted`, `ModelCrashed` | suspicion recorded; in flight calls continue; the next demand probes first |
| probe after suspicion answers | suspicion cleared; same incarnation |
| probe after suspicion finds the endpoint gone | `crashed`; reload on that demand; new incarnation |

Bounded recovery. Each crash then reload cycle counts; a completed call resets the count.
At `max_recoveries` (3) the model goes `failed` with cooldown, so a server that loads and
dies on every call stops being retried. The durable cap of three attempts per `call_id`
still applies on top.

Replacement. `tracker.replace(new_config, drain_timeout_s)`:

0. Every successor setting (slots, queue depth) passes `Scheduler.check` before the old
   record changes. A malformed config raises `ValueError` and the old model keeps
   serving; a later valid replace proceeds normally.
1. The old record moves to `unloading`; it admits nothing new.
2. Admitted calls finish on the old configuration until `drain_timeout_s`. Calls still
   running then are evicted: cancelled through their own child `CancelToken`, a request a
   remote server may ignore. The router settles that attempt `lost` and reruns the call on
   the successor, not as an operator cancel, within the durable three attempt cap.
   The commit boundary is the tracker lock: a finished call seals its `Use` before
   `journal.commit`, and eviction skips sealed uses. A sealed call counts as drained and
   commits on the old incarnation; an evicted call's late result, even a successful one,
   never commits.
3. The old record moves to `unloaded`; the successor starts at `discovered` with the next
   generation, in the same critical section. `Scheduler.configure` takes its slot count;
   `ProviderHealth.reset` clears circuits, demotion, and cached health for the name. An
   exception during the drain still completes this step before it propagates: the
   transition only moves forward, so the name never stays `unloading` and the retired
   configuration never serves again.
4. A call arriving during the drain waits up to `replace_wait_s` for the successor, then
   selects again: capability, privacy, and the egress grant are judged against the new
   configuration, so a replacement can neither bypass `inference.cloud` nor silently
   truncate context. With no wait budget it fails over to the next candidate. Either way
   no attempt or budget is consumed before dispatch.

Conversations need no migration: the next call resends the full context from SQLite. A
committed call records the tracker incarnation in `inference_calls.instance_ref`
(`name:generation.incarnation`), so audit can tell answers from different incarnations.

The tracker reuses `Scheduler` (sole owner of slots and queues), `ProviderHealth`
(circuits and auth blocks; `blocked` now separates them from the eager probe), and
`CancelToken`. Its `in_flight` count limits nothing; it only tells a replacement when the
drain finished.

### Manual live smoke (observed, not CI)

After PR #15 merged, a manual run routed a call through `OpenAICompatProvider` to an
externally managed SGLang/MLX server serving `mlx-community/Qwen3-4B-4bit`. The answer
committed durably to SQLite, and constructing a new supervisor and replaying the same
call returned the committed answer with zero provider calls. This is observed evidence
from one operator run on one host. CI never contacts a model server and does not
guarantee this behavior; the deterministic suite proves the same properties against
`FakeProvider` and the loopback fixture. The tracker itself has not yet run against a live
server.

## Inference executor and daemon integration (v0.3 step 6)

Implements step 6 of `../architecture/inference-router.md`. A model call can take 30 to
120 s; the daemon must keep renewing its lease, polling GitHub, and applying operator
requests meanwhile, without giving up single writer SQLite, fencing, replay, replacement
safety, or cancellation.

Threads and ownership:

| Thread | Owns | Never does |
|---|---|---|
| coordinator (`run_forever`) | the supervisor connection: select, reserve, commit, continuation, ack | provider I/O, probes, waits on a model |
| executor pool (`InferenceExecutor`) | `tracker.admit` (load, probe, replacement wait) and stream collection | any SQLite access; a typed `Completion` is its only output |
| heartbeat | its own connection: renewals, drain deadline, grace abort | anything else |

`InferenceRouter` now runs one attempt as phases (`begin`, `claim`, `load`, `reserve`,
`execute`, `settle`, `advance`). `complete()` runs them inline with unchanged behavior; the
executor runs `load` and `execute` on its threads and the rest on the coordinator, so both
paths share one scheduler, one budget, and the PR #17 seal before commit ordering.
`check_same_thread` makes an executor touching the coordinator's connection an error, and
a test traces every statement to the coordinator thread.

Bounds. Executor threads default to the provider slot total and never grow. Slots are
claimed without queueing, so every job belongs to a call that already holds a slot and no
executor waits on another job: no deadlock. Calls in flight are capped at
`completion_depth`, one job each, so a completion never blocks. A full provider or a full
executor refuses with `Overloaded` before anything is reserved.

Event ownership. A handler returns an `InferenceTask` instead of blocking. The event stays
`pending` and claimed in memory until the call settles and its continuation runs; only
then is it acked. Replay and redelivery skip claimed events, so one event never runs
twice at once. Outcomes:

| Outcome | Event |
|---|---|
| committed (or already done on replay) | continuation, then ack |
| terminal (`AttemptsExhausted`, `CallCancelled`, policy refusal) | error continuation (responsibility blocked), then ack |
| retryable (`Overloaded`, `ModelUnavailable`, `Timeout` under the cap, ...) | released; redelivered after `retry_after` with the same call_id |
| cancelled by the drain | released; the successor replays it |
| `FencedError` | dropped without any write; no ack, no effect |

Restart recovery is unchanged: it settles abandoned reservations, then replays pending
events, and the replayed handler reissues its call. Recovery never dispatches a call by
itself.

Shutdown:

| Signal | Behavior | Exit |
|---|---|---|
| SIGTERM, calls finish inside the deadline | admission frozen, lease renewed, completions commit and ack | 0 |
| SIGTERM, a call outlives the deadline | cancelled through its token, settled lost, event pending | 5 |
| SIGTERM, provider ignores cancel | dropped and settled lost 0.5 s before the heartbeat's grace abort; its thread holds no connection | 5 |
| SIGKILL | nothing assumed; the successor settles the reservation lost and replays the event | n/a |
| lease lost or taken over | late completion fails the fence; no message, ack, or effect | 4 |

Output safety. Commits record `finish_reason`, and a replay sees it. The demonstration
adapter (`tests/inference_adapter.py`, `AsyncAssistantAdapter`) posts a reply through the
effect journal only for a complete, plain answer. A `length` or `tool_calls` finish, an
empty answer, or text with a `<think>` marker stays committed as data and blocks the
responsibility. Model text is never parsed into a command. Reasoning extraction is model
specific and tracked separately.

Evidence (`test_monitoring_and_controls_continue_while_inference_blocks`, local run): with
one call blocked in the provider, the daemon completed 5 GitHub polls 0.05 to 0.10 s
apart, delivered a new review notification 0.38 s after the block began, and applied a
`watch` control 0.43 s after. The call then committed once and its event acked once.

`stark.py` is unchanged: no provider is configured for the real CLI in this step.

## Live inference acceptance (v0.3 step 7)

Implements step 7 of `../architecture/inference-router.md`: the production daemon
(`run_forever`, `InferenceRouter`, `ModelTracker`, `InferenceExecutor`, the journal, the
fenced lease, deferred event ownership) against a real SGLang server, plus a cloud path
gated on explicit opt in. CI never contacts a model; the harness runs only by hand.

### Run it

The harness never starts or stops a model server. It probes `GET {base}/models`, requires
the model id, and exits 3 without touching any database when the probe fails.

```sh
cd prototype
GAMESHARK_LIVE_LOCAL_URL=http://127.0.0.1:30000/v1 \
GAMESHARK_LIVE_LOCAL_MODEL=mlx-community/Qwen3-4B-4bit \
GAMESHARK_LIVE_LOCAL_CONTEXT=40960 \
GAMESHARK_LIVE_LOCAL_SLOTS=4 \
uv run python -m live.smoke --local --cloud --out live/results/run-local
```

| Variable | Required | Meaning |
|---|---|---|
| `GAMESHARK_LIVE_LOCAL_URL` | local | loopback IP literal base URL (`localhost` refused) |
| `GAMESHARK_LIVE_LOCAL_MODEL` | local | model id the server must list |
| `GAMESHARK_LIVE_LOCAL_CONTEXT` | no (40960) | advertised context window |
| `GAMESHARK_LIVE_LOCAL_SLOTS` | no (4) | provider slots; keep at or below the server's `max_running_requests` |
| `GAMESHARK_CLOUD_OPT_IN` | cloud | must be `1`; without it cloud scenarios record `not_run` |
| `GAMESHARK_CLOUD_URL`, `_MODEL`, `_API_KEY` | cloud | HTTPS, non loopback endpoint; the key reaches only the daemon subprocess |
| `GAMESHARK_CLOUD_PRICE_IN_MICROS`, `_OUT_MICROS` | no (1, 1) | nonzero, so the paid soft budget path engages |
| `GAMESHARK_CLOUD_CONTEXT`, `_SLOTS` | no (8192, 2) | cloud capabilities |

Other modes: `--policy` runs only the fake cloud policy checks (no server); `--only NAME`
selects local scenarios; `--keep-db` keeps the temporary databases. Output:
`results.json` (machine readable), `summary.md`, and one log per daemon. Exit 0 when
every check passed.

### How it works

`live/smoke.py` builds a fresh temporary SQLite database per scenario, runs `stark.py
watch` so the GitHub monitor has a duty, and drives real `live.daemon` subprocesses
through `control_requests`, signals, and SQLite reads, the same way the step 6 tests do.
`live/daemon.py` is the step 6 test worker with an `OpenAICompatProvider` from the
environment, wrapped in `ObservedProvider` (`live/observed.py`). The wrapper only
timestamps dispatch, first chunk, cancel seen, end, and error, and counts concurrent
calls; chunks, results, errors, health, and the config fingerprint pass through
unchanged. Every prompt is synthetic and carries a per run nonce, so one run's prompts
never share a server prefix cache entry with another run's.

### CI tested versus manually observed

| Behavior | CI (`tests/test_live_harness.py`, loopback fixture, FakeProvider) | Manually observed against SGLang |
|---|---|---|
| Probe refusal, exit 3, no database | yes | not needed |
| Cloud requires opt in, every variable, HTTPS | yes | n/a |
| Wrapper records latency, usage, structure, cancel; changes nothing | yes | yes |
| Reasoning marked answer commits and never posts | yes | yes |
| Policy refusals before dispatch; soft budget settlement | yes (fake cloud in the real daemon) | same fake cloud checks, rerun in the live run |
| Auth failure is terminal and leaks no key | yes (401 fixture) | not run: no cloud credentials |
| Real streaming, latency, slots, cancel, restart, takeover | no | yes, run 1 below |

### Results, 2026-10-15 (run 1, all checks passed)

Server: externally managed SGLang on an Apple silicon Mac, `mlx-community/Qwen3-4B-4bit`,
`max_model_len` 40960, `max_running_requests` 8; harness slots 4. Evidence:
`live/results/2026-10-15-sglang-qwen3-4b-run1.json` and `.md`.

| # | Scenario | Observed |
|---|---|---|
| 1 | Generate from the async handler | `/no_think` still yields `<think>\n\n</think>\n\nRed.`, finish `stop`, usage 42 in, 7 out. Committed once, `inference_calls.finish_reason=stop`; the adapter blocked it `UnvalidatedReasoning`; zero game moves. At 16 tokens: finish `length`, blocked `IncompleteAnswer`. Markers kept verbatim in the message row. |
| 2 | Latency and usage | Cold first call TTFT 0.65 s. Warm, 5 calls: TTFT p50 0.065 s, max 0.067 s; completion p50 0.137 s for 6 or 7 tokens. Provider usage equals ledger `tokens_in`/`tokens_out` on every call. Decode about 86 tokens/s (1024 tokens in 11.97 s). |
| 3 | Other duties while streaming | 5 GitHub polls 0.05 to 0.25 s apart, a review notification at 0.32 s, and a `watch` control applied at 0.37 s, all while one call streamed. |
| 4 | Durable commit, same identity | SIGTERM exit 0, then the same owner restarted: uuid unchanged, message and ledger rows identical, zero dispatches. |
| 5 | Replay dispatches nothing | SIGKILL at E4 (after commit, before ack); the restarted daemon acked through the short circuit with 0 provider requests, `replayed=true`, ledger `[1 settled]`. |
| 6 | Cancel an active stream | SIGTERM with a 1 s drain deadline after 127 streamed chunks: `ProviderCancelled` 0.3 ms after the token fired, exit 5 at 1.18 s, ledger `[1 lost]`, event pending, call pending, no message. The successor reran the same call_id as attempt 2 (ledger `[1 lost, 2 settled]`). Server side abort: UNKNOWN; this server exposes no metrics or load endpoint. |
| 7 | Concurrency to the slot limit | 7 calls with 4 slots: in flight at dispatch `1,2,3,4,1,2,3`, peak 4, never above. 3 executor refusals before reservation, redelivered with the same call_id; 7 dispatches, each call one attempt and one message. |
| 8 | No leaks after overload | Exit leak line all zero (tasks, jobs, completions, claims, live reservations, threads); zero `reserved` ledger rows. |
| 9 | Restart with an unfinished call | SIGKILL after the first chunk, three times: attempts 1, 2, 3 on one call_id; the fourth daemon dispatched nothing and blocked the duty `AttemptsExhausted`; ledger `[1 lost, 2 lost, 3 lost]`; no message. Separately, one kill and a clean restart committed attempt 2. |
| 10 | Fencing | Owner A paused mid stream past lease expiry; B took generation 3 and committed; A resumed, its stream ended, its commit failed the fence, exit 4. The only message carries generation 3. |
| | Policy (fake cloud in the real daemon) | `local_only` with every grant: `EgressDenied`, 0 dispatches. `cloud_ok` without `inference.cloud`: `EgressDenied`, 0. Paid ESTIMATE bound without `inference.cloud.soft_budget`: `BudgetUnenforceable`, 0, no ledger row. With it: 1 dispatch, settled at actual usage, `soft_budget=true`. |
| | Cloud | Not run: no credentials or opt in were supplied. Cloud acceptance is not claimed. Cloud cancellation and usage behavior remain undocumented. |

Soft overrun observed: the 16 token call reserved 41 tokens (whitespace word estimate)
and used 71, which `InferenceJournal.overruns()` reports, as designed for untrusted bounds.

### Server finding: SGLang prefix cache returns another request's output

After clients abort streams mid generation (SIGKILL of the daemon), a later request with
an identical prompt returned text unrelated to it: the counting prompt answered
`the sum of the first three primes.` in run 1 and
`hexagon. It's also the number of minutes in an hour...` in a development run. The same
request sent with curl, outside GameShark, reproduced it byte for byte; changing one
token of the system prompt restored normal counting. In run 2
(`live/results/2026-10-15-sglang-qwen3-4b-run2.json`) degradation spread to fresh
prompts: the counting prompt returned `6000.` after 10 tokens, so the cancel scenario had
no live stream to cancel and failed, and `/no_think` produced a full reasoning trace.
GameShark handled every answer by its contract (committed once, gated, fenced). The
harness flags these answers as `server_on_topic=false`, a diagnostic outside the pass
criteria. Restarting or flushing the server is the operator's call; the harness does
neither.

### Limitations

- One host, one server, one model. Qwen3 always emits think markers under `/no_think`, so
  the plain answer success path ran live only through corrupted server output (run 1,
  scenario 9: committed and posted). A clean plain answer model was not available and the
  harness may not start one; CI covers the success path with the fixture and FakeProvider.
- The adapter gates structure, not meaning: a plain but wrong answer posts as a reply. It
  is data, never parsed into a command.
- Server side abort after cancel is unobserved; the ledger charges the full reservation.
- Cloud: untested live. Auth redaction, egress, and budget gating are CI tested only.
- Latencies are single run observations on a warm machine, not benchmarks.

## Persistent memory (Phase 4.2)

Design: `../architecture/stark-memory.md`. Facts the user explicitly saves live in
`memories` beside the conversation, owned by Stark's identity, and reach every reply in a
block with its own byte budget (`--memory-budget`, default 1024), whatever the model.

```
/remember My parking spot is B12      (composer, StarkMac or Stark Pocket)
uv run python stark.py memory         (list, with ids and provenance)
uv run python stark.py memory forget mem-...
```

- Typed surface commands only: `memory_list`, `memory_remember`, `memory_correct`,
  `memory_forget`. Remember and correct are fenced by presence like a chat send; forget
  only by the lease. Each write is idempotent by its op id.
- Model output, retrieved text, files, and application data never write memory. Chat
  text is never scanned for facts.
- Correct keeps the id and bumps the revision; forget empties the row. A reply built on a
  memory that was forgotten or corrected before it committed is discarded and rerun.
- Forget is not erasure of the conversation: chat rows that quote the fact stay and can
  reach the model while they sit in the history window. The forget result counts them,
  and both surfaces say so.
- Durable grants `memory.write` and `memory.inject` (adapter `memory`) switch saving and
  injection off without deleting anything.

## Effects over HTTP: the failure boundary

v0.1 proved the journal against destinations that are SQLite files inside the test. A
real destination sits across a socket: a request can land while its answer is lost, and
the destination may or may not deduplicate or answer a lookup. `sims/webhook.py` sends the
same intent, dispatch, outcome sequence over HTTP, and `tests/test_webhook_effect.py`
drives it against a loopback receiver (`tests/webhook_fixture.py`) whose guarantees are
switches. No shipped command registers the adapter. `stark effects` reads and resolves
journal rows; it does not send to a receiver.

Every request carries `Idempotency-Key: <operation id>`, the same on every attempt, and
`X-GameShark-Fence: <lease generation>`. The operator states what the receiver does as a
`Contract(dedups, lookup)`; the adapter never infers it.

What the runtime guarantees alone, for any receiver: intent is durable before the first
byte leaves; the outcome is recorded only after a 2xx; a stale owner commits nothing
locally; a crash at any point leaves a state recovery can read; and no outcome is ever
guessed. What happens after an interrupted delivery depends on the receiver:

| Receiver | Reconciliation | Result | Requires |
|---|---|---|---|
| deduplicates, has lookup | lookup; adopt when found, else send again | exactly once | nothing more |
| deduplicates, no lookup | send again under the same key | exactly once; the request repeats, the consequence does not | the receiver keeps keys long enough to cover a restart |
| no deduplication, has lookup | lookup; adopt when found, else send again | exactly once | lookup reads its own writes. A lagging lookup duplicates: `test_a_lagging_lookup_without_dedup_duplicates` pins this |
| neither | refuse to guess; block and escalate | at most once | an operator resolves the block with `stark effects resolve`. An effect that never left may block too (crash point B) |

Crash windows covered, each for all four receivers:

| Window | How it is reached | Durable state at death |
|---|---|---|
| A before intent | crash label | event pending; no effect row |
| B after intent, before dispatch | crash label | effect `pending`; nothing sent |
| C after the 2xx, before the local commit | crash label, and real `SIGKILL` in a subprocess | one delivery at the receiver; effect `pending` |
| in flight: the receiver applied the request and has not answered | the parent sends `SIGKILL` while the receiver holds its answer | one delivery at the receiver; effect `pending`; the sender never learned it landed |
| D after the local commit | crash label | effect `done`; event pending |

What counts as a refusal, a transient failure, or an ambiguous outcome. The journal never
infers the class: the adapter raises it, and a lookup that cannot answer is ambiguous.

| Class | What the destination did | What the runtime does |
|---|---|---|
| Landed | POST 2xx with an id, or a lookup 200 with an id, or probe FOUND | journal `done`. No further send |
| Not landed | lookup `404 {"found": false}`, or probe ABSENT, or a deduping receiver with no lookup | send under the same operation key |
| Transient | connection never opened; timeout, reset, or HTTP error after connect; POST or lookup 408, 425, 429, or 500–599 | stay `pending`. The consecutive-refusal streak resets to 0. Retry after `Retry-After` or the default. Never blocked, never dead-lettered |
| Stale fence | POST 409 `{"error": "stale_fence"}` | `StaleFenceRejected`. Not a refusal of the effect. The streak is unchanged |
| Definitive refusal | POST 401, 403, 404, 405, 410, 422 | nothing landed. `dead_letter` on this attempt, whatever N is |
| Countable refusal | any other POST 4xx, including 400 and a 409 that is not a stale fence. 408, 425, and 429 are transient, not refusals | nothing landed. `refusal_count` increments. Under N the row stays `pending` and retries after 60 s. At N it becomes `dead_letter` |
| Ambiguous | probe UNKNOWN; POST 3xx (301, 302, 303, 307, 308, or any other redirect — never followed; a 303 after POST can mean the effect already landed); a lookup that is not 200-with-id, not `404 {"found": false}`, and not a transient status (a bare 404, a 400, a 3xx, an unreadable body) | `blocked`. The streak is not incremented and not treated as a dead letter. The runtime does not guess. N redirects in a row stay blocked |

N defaults to 3 and is the supervisor's `refusal_limit`. `--retry` resets the streak.
Dead-lettered rows appear in `stark effects list` and in `stark effects list --blocked`,
and they take `--landed`, `--retry`, and `--abandon`.

An outage is not ambiguity. A transient failure raises `EffectUnavailable`: the effect
stays `pending`, the event stays unacknowledged with a retry time (`Retry-After` when
the receiver sends one), and the next attempt reconciles before it sends. Recovery
survives a receiver that is down at restart: `start()` succeeds, the effect reports
`unavailable`, and every other adapter keeps working
(`test_a_receiver_down_at_restart_does_not_stop_recovery_or_other_duties`). A connection
that never opened sent nothing, so even the weakest receiver is retried without a block,
for as long as the process that saw the closed connection lives. "Connection refused"
here is a transport failure, not a destination rejection.

Other limits, each pinned by a test:

- A bare 404 is not proof of absence. Only `404 {"found": false}` reads as absent, so a
  lookup declared for a receiver that has none blocks on first use with nothing sent.
- A receiver that ignores the fence cannot stop a stale owner that got past local
  fencing. Deduplication hides the repeat; without it the stale request applies.
- A countable refusal (a 400) delivers nothing and, under N, retries after 60 s. A
  definitive refusal (a non-transient 4xx in the definitive set) dead-letters immediately.
  A redirect does neither: it blocks. There is still no request signing.

## Handoff fuzz

The scenario tests (`test_presence.py`, `test_gateway.py`, `test_net_gateway.py`) cover
the orderings someone thought of. Two seeded fuzzers cover the rest.

`tests/test_presence_fuzz.py` drives `PresenceManager` with a fake clock: jacks from
every surface, replays and reused ids, right and wrong generations, drafts, disconnects,
revocations, deadlines crossed by any amount, restarts, and owner takeovers whose old
owner keeps writing. After every step it checks the durable state: one active surface
and at most one open handoff (P1); only the holder at the current generation passes the
guard, and no generation changes hands (P2); handoffs move only forward and commit to one
generation (P3); every change has a rightful cause (only the source commits, only the
target acks before its deadline, only a deadline, a lost target, or a revocation undoes);
a refusal changes nothing; a fenced owner changes nothing; and nothing stays open past
its deadlines. The default is 30 seeds of 250 steps. A failure prints its seed and its
last steps and replays exactly. The file also breaks five rules of the real class, one
at a time, and requires the same budget to notice each.

`tests/test_gateway_fuzz.py` runs the protocol on the wire: headless Mac, pad, and phone
clients (`gameshark/gateway_client.py`, the frames StarkKit speaks) against the real
gateway, coordinator loop, and clock, over the Unix socket and pinned TLS. Steps include
resends, resends with other text, stale generations, dropped sessions, app relaunches,
held replies, waiting out a deadline, and a runtime relaunch. It checks from outside the
process that every accepted message exists once, at its seq, under a generation that
belonged to its sender; that a refusal left nothing; that the conversation has no gap
and never two replies in a row; and that identity never changes. Process death on this
path is covered by `test_gateway_daemon.py`, which kills the real daemon.

Neither fuzzer found a defect in the handoff protocol. Device behavior (audio, app
lifecycle on iOS) is outside both.

## Inference failures at the surface

`tests/test_chat_failover.py` runs Stark's reply path end to end (gateway, `SurfaceAPI`,
chat adapter, executor, router, HTTP provider against the loopback SSE fixture) under
each failure a model server can produce, and reads what a surface would show.

| Condition | Surface state | Then |
|---|---|---|
| 429 with `Retry-After` | `waiting`, error `RateLimited`, retry time from the server | one reply; ledger `lost`, `settled` |
| 500 or 503 | `waiting`, error `ProviderUnavailable` | one reply |
| stream cut after partial text | `waiting`, error `StreamInterrupted`; the partial text reaches no row and no push | one complete reply |
| three failures in a row | `failed`, error `AttemptsExhausted`, durable across restart | `retry_reply` answers once |
| local model fails, cloud fallback granted, conversation `cloud_ok` | none; the fallback answers | the call records `provider=cloud`, `degraded=1`; the next turn returns to local with the cloud's turn in context |
| local model gone, conversation local only (the default) | `waiting`, error `ModelUnavailable` | no cloud request, with a cloud provider configured and granted; answers when local returns |
| cloud grant revoked mid run, local still failing | `waiting`, then `failed` with `AttemptsExhausted` | no further cloud request; `retry_reply` answers on local once it returns |

Across the model switch the conversation keeps one ordered history and one reply per
turn, the failed local attempt is charged once, no reservation stays open, and a local
only memory never appears in the cloud request and returns, within its own budget, on the
next local turn. The `stark run` CLI configures one provider; a fallback flag is not
shipped, because sending Stark's conversation to a cloud endpoint is an operator
decision.

## The `stark` command and `stark doctor`

The package installs a `stark` console command (`[project.scripts]` in `pyproject.toml`),
the same CLI as `python stark.py`. `uv run stark ...` works from this directory, and
`uv build` produces a wheel that carries it.

`stark doctor` is a preflight that observes and repairs nothing: Python and SQLite
versions, the platform, the database (identity, lease, responsibilities by state, blocked
effects, pending events, undelivered drafts), whether a daemon holds the instance lock,
where the GitHub token would come from, the inference endpoint, and the gateway
directory and token modes. It creates no database, lock, directory, or token, and it
opens an existing database read only, so it applies no schema and changes no byte of the
file. It sends one `GET {base}/models` to the endpoint you name and one ping to a daemon
that already serves; `--offline` sends nothing. Exit 1 when a check fails. `--json` for
tools.

## Actual test results

The listing below was recorded at v0.3 step 7 on macOS. The suite has grown since; run
`uv run pytest -q` for the current count.

```
platform darwin -- Python 3.12.13, pytest-9.1.1, pluggy-1.6.0
tests/test_daemon.py::test_responsibility_survives_sigkill_without_second_prompt PASSED
tests/test_daemon.py::test_second_daemon_refused_and_cli_requests_reach_running_daemon PASSED
tests/test_daemon.py::test_token_revocation_blocks_survives_restart_and_resumes PASSED
tests/test_daemon.py::test_actionable_event_survives_restarts_until_acked PASSED
tests/test_daemon_inference.py::test_monitoring_and_controls_continue_while_inference_blocks PASSED
tests/test_daemon_inference.py::test_sigkill_at_crash_point_in_the_daemon_recovers_to_one_answer[E1_before_reserve] PASSED
tests/test_daemon_inference.py::test_sigkill_at_crash_point_in_the_daemon_recovers_to_one_answer[E2_after_reserve] PASSED
tests/test_daemon_inference.py::test_sigkill_at_crash_point_in_the_daemon_recovers_to_one_answer[E3_after_provider] PASSED
tests/test_daemon_inference.py::test_sigkill_at_crash_point_in_the_daemon_recovers_to_one_answer[E4_after_commit] PASSED
tests/test_daemon_inference.py::test_sigkill_during_active_http_inference_recovers_without_duplicates PASSED
tests/test_daemon_inference.py::test_sigterm_drains_a_short_call_and_cancels_a_long_one PASSED
tests/test_daemon_inference.py::test_sigterm_with_a_provider_ignoring_cancel_ends_before_the_grace_abort PASSED
tests/test_daemon_inference.py::test_stale_owner_completion_after_takeover_writes_nothing PASSED
tests/test_drain.py::test_sigterm_idle_drains_releases_and_successor_fences PASSED
tests/test_drain.py::test_drain_finishes_in_flight_work_and_refuses_successor_until_release PASSED
tests/test_drain.py::test_drain_deadline_cancels_and_successor_finishes_exactly_once PASSED
tests/test_drain.py::test_non_cooperative_stall_aborts_at_grace_and_releases PASSED
tests/test_drain.py::test_sigkill_mid_drain_keeps_successor_out_until_expiry PASSED
tests/test_drain.py::test_stale_owner_completion_is_fenced_after_takeover PASSED
tests/test_expired_lease.py::test_expired_owner_with_no_successor_commits_nothing PASSED
tests/test_expired_lease.py::test_expiry_boundary_rejects_at_expires_at PASSED
tests/test_expired_lease.py::test_missing_lease_row_fails_closed[0] PASSED
tests/test_expired_lease.py::test_missing_lease_row_fails_closed[1] PASSED
tests/test_expired_lease.py::test_renewed_lease_commits_past_original_ttl PASSED
tests/test_expired_lease.py::test_draining_owner_commits_while_renewed_then_fences_on_expiry PASSED
tests/test_expired_lease.py::test_released_draining_owner_commits_nothing PASSED
tests/test_expired_lease.py::test_old_generation_fenced_after_takeover PASSED
tests/test_expired_lease.py::test_late_completion_fails_instead_of_recording_success PASSED
tests/test_expired_lease.py::test_expiry_during_transaction_commits_before_any_takeover PASSED
tests/test_github_monitor.py::test_assign_then_quiet_poll_delivers_nothing PASSED
tests/test_github_monitor.py::test_new_review_delivers_and_dedups_on_repoll PASSED
tests/test_github_monitor.py::test_classification_kinds_and_relevance PASSED
tests/test_github_monitor.py::test_review_with_lower_id_than_prior_comment_is_not_lost PASSED
tests/test_github_monitor.py::test_inline_comments_roll_up_into_their_review PASSED
tests/test_github_monitor.py::test_ci_in_progress_then_failure_then_recovery PASSED
tests/test_github_monitor.py::test_ci_cancelled_on_head_notifies_once PASSED
tests/test_github_monitor.py::test_ci_success_after_cancelled_is_recovery PASSED
tests/test_github_monitor.py::test_ci_cancelled_again_on_rerun_does_not_duplicate PASSED
tests/test_github_monitor.py::test_ci_cancelled_on_superseded_commit_stays_silent PASSED
tests/test_github_monitor.py::test_checks_unavailable_degrades_without_blocking PASSED
tests/test_github_monitor.py::test_baseline_records_history_without_notifying PASSED
tests/test_github_monitor.py::test_outage_backs_off_durably_then_catches_up PASSED
tests/test_github_monitor.py::test_rate_limit_pauses_until_reset_and_long_waits_notify_once PASSED
tests/test_github_monitor.py::test_offline_gap_catches_up_and_reports PASSED
tests/test_github_monitor.py::test_github_auth_revoked_blocks_notifies_once_and_resumes_explicitly PASSED
tests/test_github_monitor.py::test_merged_pr_notifies_and_completes_responsibility PASSED
tests/test_github_monitor.py::test_duplicate_inbox_delivery_absorbed PASSED
tests/test_github_monitor.py::test_revoke_github_read_stops_monitoring_safely PASSED
tests/test_github_monitor.py::test_crash_mid_delivery_recovers_without_duplicate PASSED
tests/test_github_monitor.py::test_real_subprocess_kill_mid_monitor_then_recover PASSED
tests/test_github_monitor.py::test_review_on_page_25_delivers_once_and_history_stays_quiet PASSED
tests/test_github_monitor.py::test_backfill_resumes_across_restart_without_duplicates PASSED
tests/test_github_monitor.py::test_rate_limit_mid_walk_backs_off_and_loses_nothing PASSED
tests/test_github_monitor.py::test_crash_while_marking_seen_never_strands_a_hole PASSED
tests/test_github_rest.py::test_snapshot_reads_every_stream_and_normalizes PASSED
tests/test_github_rest.py::test_pagination_follows_link_and_skips_etag_for_multipage PASSED
tests/test_github_rest.py::test_etag_304_survives_and_yields_no_items PASSED
tests/test_github_rest.py::test_http_failures_map_to_typed_errors[401-headers0-body0-AuthRevoked] PASSED
tests/test_github_rest.py::test_http_failures_map_to_typed_errors[403-headers1-body1-AuthRevoked] PASSED
tests/test_github_rest.py::test_http_failures_map_to_typed_errors[404-headers2-body2-AuthRevoked] PASSED
tests/test_github_rest.py::test_http_failures_map_to_typed_errors[403-headers3-body3-RateLimited] PASSED
tests/test_github_rest.py::test_http_failures_map_to_typed_errors[403-headers4-body4-RateLimited] PASSED
tests/test_github_rest.py::test_http_failures_map_to_typed_errors[429-headers5-body5-RateLimited] PASSED
tests/test_github_rest.py::test_http_failures_map_to_typed_errors[502-headers6-body6-TransientOutage] PASSED
tests/test_github_rest.py::test_secondary_rate_limit_carries_retry_after PASSED
tests/test_github_rest.py::test_connection_refused_is_transient PASSED
tests/test_github_rest.py::test_checks_forbidden_degrades_instead_of_blocking PASSED
tests/test_github_rest.py::test_client_only_ever_sends_get PASSED
tests/test_github_rest.py::test_first_read_past_page_cap_reaches_the_tail PASSED
tests/test_github_rest.py::test_truncated_first_read_warns_then_backfills PASSED
tests/test_github_rest.py::test_steady_state_reads_page_one_and_the_tail_only PASSED
tests/test_github_rest.py::test_page_boundary_changes_between_polls[delete_then_append] PASSED
tests/test_github_rest.py::test_page_boundary_changes_between_polls[grow_two_pages] PASSED
tests/test_github_rest.py::test_deletion_during_a_walk_loses_nothing PASSED
tests/test_github_rest.py::test_fault_mid_walk_raises_then_retry_recovers[fault0-RateLimited] PASSED
tests/test_github_rest.py::test_fault_mid_walk_raises_then_retry_recovers[fault1-RateLimited] PASSED
tests/test_github_rest.py::test_fault_mid_walk_raises_then_retry_recovers[fault2-TransientOutage] PASSED
tests/test_github_rest.py::test_pending_review_is_never_a_stop_page PASSED
tests/test_github_rest.py::test_capped_check_runs_report_truncation PASSED
tests/test_inference_contracts.py::test_values_are_frozen PASSED
tests/test_inference_contracts.py::test_request_snapshots_its_context PASSED
tests/test_inference_contracts.py::test_request_rejects_invalid_fields[kw0] PASSED
tests/test_inference_contracts.py::test_request_rejects_invalid_fields[kw1] PASSED
tests/test_inference_contracts.py::test_request_rejects_invalid_fields[kw2] PASSED
tests/test_inference_contracts.py::test_request_rejects_invalid_fields[kw3] PASSED
tests/test_inference_contracts.py::test_request_rejects_invalid_fields[kw4] PASSED
tests/test_inference_contracts.py::test_request_rejects_invalid_fields[kw5] PASSED
tests/test_inference_contracts.py::test_capabilities_reject_invalid_fields[kw0] PASSED
tests/test_inference_contracts.py::test_capabilities_reject_invalid_fields[kw1] PASSED
tests/test_inference_contracts.py::test_capabilities_reject_invalid_fields[kw2] PASSED
tests/test_inference_contracts.py::test_capabilities_reject_invalid_fields[kw3] PASSED
tests/test_inference_contracts.py::test_request_carries_no_identity PASSED
tests/test_inference_contracts.py::test_completion_belongs_to_the_call_not_the_provider PASSED
tests/test_inference_contracts.py::test_output_is_deterministic_per_request PASSED
tests/test_inference_contracts.py::test_stream_completes_with_usage PASSED
tests/test_inference_contracts.py::test_max_tokens_truncates_with_length_finish PASSED
tests/test_inference_contracts.py::test_closed_stream_has_no_result PASSED
tests/test_inference_contracts.py::test_interleaved_calls_never_cross PASSED
tests/test_inference_contracts.py::test_concurrent_calls_keep_their_own_results PASSED
tests/test_inference_contracts.py::test_fault_at_chunk_index[0] PASSED
tests/test_inference_contracts.py::test_fault_at_chunk_index[1] PASSED
tests/test_inference_contracts.py::test_fault_at_chunk_index[3] PASSED
tests/test_inference_contracts.py::test_fault_at_chunk_index[8] PASSED
tests/test_inference_contracts.py::test_fault_on_first_attempt_only_and_counts PASSED
tests/test_inference_contracts.py::test_pre_dispatch_refusals_are_not_invocations PASSED
tests/test_inference_contracts.py::test_cancel_before_first_chunk PASSED
tests/test_inference_contracts.py::test_cancel_wakes_a_long_delay PASSED
tests/test_inference_contracts.py::test_cancel_beats_expired_deadline PASSED
tests/test_inference_contracts.py::test_expired_deadline_yields_no_chunks PASSED
tests/test_inference_contracts.py::test_delay_crossing_deadline_times_out_mid_stream PASSED
tests/test_inference_contracts.py::test_cancel_token_wait PASSED
tests/test_inference_contracts.py::test_error_classification[ProviderUnavailable-True-False] PASSED
tests/test_inference_contracts.py::test_error_classification[ModelCrashed-True-False] PASSED
tests/test_inference_contracts.py::test_error_classification[Timeout-True-False] PASSED
tests/test_inference_contracts.py::test_error_classification[RateLimited-True-False] PASSED
tests/test_inference_contracts.py::test_error_classification[Overloaded-True-True] PASSED
tests/test_inference_contracts.py::test_error_classification[StreamInterrupted-True-False] PASSED
tests/test_inference_contracts.py::test_error_classification[ContextConflict-True-True] PASSED
tests/test_inference_contracts.py::test_error_classification[CapabilityUnsupported-False-True] PASSED
tests/test_inference_contracts.py::test_error_classification[ContextTooLong-False-True] PASSED
tests/test_inference_contracts.py::test_error_classification[BudgetExceeded-False-True] PASSED
tests/test_inference_contracts.py::test_error_classification[EgressDenied-False-True] PASSED
tests/test_inference_contracts.py::test_error_classification[AuthFailed-False-False] PASSED
tests/test_inference_contracts.py::test_error_classification[InvalidRequest-False-False] PASSED
tests/test_inference_contracts.py::test_error_classification[ProviderCancelled-False-False] PASSED
tests/test_inference_contracts.py::test_error_classification[AttemptsExhausted-False-False] PASSED
tests/test_inference_contracts.py::test_errors_carry_retry_hints PASSED
tests/test_inference_contracts.py::test_health_is_scripted_and_counted PASSED
tests/test_inference_executor.py::test_event_stays_pending_during_inference_then_acks_once PASSED
tests/test_inference_executor.py::test_only_the_coordinator_thread_touches_the_connection PASSED
tests/test_inference_executor.py::test_retryable_failure_releases_the_event_and_redelivery_reuses_the_call_id PASSED
tests/test_inference_executor.py::test_retries_exhaust_to_a_blocked_responsibility_and_one_ack PASSED
tests/test_inference_executor.py::test_draining_owner_starts_no_inference_and_keeps_the_event PASSED
tests/test_inference_executor.py::test_concurrent_calls_stay_within_provider_slots PASSED
tests/test_inference_executor.py::test_completion_depth_bounds_calls_in_flight PASSED
tests/test_inference_executor.py::test_late_completion_after_lease_loss_commits_and_acks_nothing[expired] PASSED
tests/test_inference_executor.py::test_late_completion_after_lease_loss_commits_and_acks_nothing[takeover] PASSED
tests/test_inference_executor.py::test_replacement_evicts_an_unsealed_completion_and_the_successor_answers PASSED
tests/test_inference_executor.py::test_sealed_completion_drains_on_the_old_configuration PASSED
tests/test_inference_executor.py::test_unusable_answers_commit_as_data_but_cause_no_effect[script0-IncompleteAnswer] PASSED
tests/test_inference_executor.py::test_unusable_answers_commit_as_data_but_cause_no_effect[script1-UnvalidatedReasoning] PASSED
tests/test_inference_executor.py::test_unusable_answers_commit_as_data_but_cause_no_effect[script2-UnvalidatedReasoning] PASSED
tests/test_inference_executor.py::test_unusable_answers_commit_as_data_but_cause_no_effect[script3-EmptyAnswer] PASSED
tests/test_inference_executor.py::test_unusable_answers_commit_as_data_but_cause_no_effect[script4-UnsupportedFinish:tool_calls] PASSED
tests/test_inference_executor.py::test_crash_point_in_the_async_path_recovers_to_one_answer[E1_before_reserve] PASSED
tests/test_inference_executor.py::test_crash_point_in_the_async_path_recovers_to_one_answer[E2_after_reserve] PASSED
tests/test_inference_executor.py::test_crash_point_in_the_async_path_recovers_to_one_answer[E3_after_provider] PASSED
tests/test_inference_executor.py::test_crash_point_in_the_async_path_recovers_to_one_answer[E4_after_commit] PASSED
tests/test_inference_journal.py::test_ask_commits_one_message_settles_ledger_and_posts_once PASSED
tests/test_inference_journal.py::test_crash_point_recovers_to_one_answer_50_seeds[E1_before_reserve] PASSED
tests/test_inference_journal.py::test_crash_point_recovers_to_one_answer_50_seeds[E2_after_reserve] PASSED
tests/test_inference_journal.py::test_crash_point_recovers_to_one_answer_50_seeds[E3_after_provider] PASSED
tests/test_inference_journal.py::test_crash_point_recovers_to_one_answer_50_seeds[E4_after_commit] PASSED
tests/test_inference_journal.py::test_sigkill_at_crash_point_recovers_to_one_answer[E1_before_reserve] PASSED
tests/test_inference_journal.py::test_sigkill_at_crash_point_recovers_to_one_answer[E2_after_reserve] PASSED
tests/test_inference_journal.py::test_sigkill_at_crash_point_recovers_to_one_answer[E3_after_provider] PASSED
tests/test_inference_journal.py::test_sigkill_at_crash_point_recovers_to_one_answer[E4_after_commit] PASSED
tests/test_inference_journal.py::test_replay_of_done_call_short_circuits_without_provider PASSED
tests/test_inference_journal.py::test_duplicate_commit_of_one_reservation_writes_one_row PASSED
tests/test_inference_journal.py::test_concurrent_commits_of_two_attempts_keep_only_the_latest PASSED
tests/test_inference_journal.py::test_concurrent_commit_of_one_reservation_from_two_connections PASSED
tests/test_inference_journal.py::test_concurrent_calls_on_distinct_conversations_all_commit PASSED
tests/test_inference_journal.py::test_two_calls_on_one_conversation_conflict_then_rebase PASSED
tests/test_inference_journal.py::test_foreign_chunks_and_results_are_rejected_and_write_nothing PASSED
tests/test_inference_journal.py::test_stale_owner_cannot_commit_after_takeover PASSED
tests/test_inference_journal.py::test_released_owner_cannot_commit PASSED
tests/test_inference_journal.py::test_expired_owner_with_no_successor_cannot_commit PASSED
tests/test_inference_journal.py::test_same_generation_zombie_cannot_commit_a_settled_attempt PASSED
tests/test_inference_journal.py::test_append_is_idempotent_and_refuses_conflicts PASSED
tests/test_inference_journal.py::test_call_and_conversation_ownership_are_enforced PASSED
tests/test_inference_journal.py::test_attempt_cap_survives_crash_loop_restarts PASSED
tests/test_inference_journal.py::test_drain_cancel_mid_stream_keeps_partial_text_out_and_call_pending PASSED
tests/test_inference_journal.py::test_operator_cancel_discards_a_late_result_and_never_reruns PASSED
tests/test_inference_journal.py::test_interrupted_stream_commits_nothing PASSED
tests/test_inference_journal.py::test_pre_dispatch_refusal_consumes_no_attempt_or_budget PASSED
tests/test_inference_journal.py::test_reservation_is_durable_before_dispatch_and_lost_charges_in_full PASSED
tests/test_inference_journal.py::test_provider_swap_keeps_identity_and_resends_full_context PASSED
tests/test_inference_journal.py::test_effect_citing_an_uncommitted_call_is_refused PASSED
tests/test_inference_router.py::test_local_only_never_reaches_cloud_even_when_local_fails PASSED
tests/test_inference_router.py::test_egress_revocation_is_durable_and_stops_cloud PASSED
tests/test_inference_router.py::test_revocation_after_selection_is_caught_inside_the_reserve_txn PASSED
tests/test_inference_router.py::test_policy_refusal_never_becomes_cloud_fallback PASSED
tests/test_inference_router.py::test_capability_constraint_and_context_window_filtering PASSED
tests/test_inference_router.py::test_local_first_by_default_and_configured_preference PASSED
tests/test_inference_router.py::test_unhealthy_and_rate_limited_providers_are_filtered PASSED
tests/test_inference_router.py::test_retryable_failure_falls_back_and_records_degraded PASSED
tests/test_inference_router.py::test_cancellation_mid_stream_is_terminal_without_fallback PASSED
tests/test_inference_router.py::test_failure_after_dispatch_charges_and_refusal_before_dispatch_does_not PASSED
tests/test_inference_router.py::test_at_most_three_attempts_across_restart PASSED
tests/test_inference_router.py::test_auth_failure_is_terminal_until_config_changes PASSED
tests/test_inference_router.py::test_auth_block_keeps_provider_out_of_other_calls PASSED
tests/test_inference_router.py::test_budget_exhaustion_refuses_before_dispatch_and_resets PASSED
tests/test_inference_router.py::test_lost_and_outstanding_reservations_count_across_restart PASSED
tests/test_inference_router.py::test_concurrent_admissions_never_oversubscribe_the_final_reservation PASSED
tests/test_inference_router.py::test_untrusted_paid_cloud_needs_soft_grant_and_reports_overrun PASSED
tests/test_inference_router.py::test_trusted_bound_violation_is_hard_overrun_and_demotes PASSED
tests/test_inference_router.py::test_local_untrusted_runs_soft_without_a_grant PASSED
tests/test_inference_router.py::test_fifo_queue_capacity_and_slot_release PASSED
tests/test_inference_router.py::test_queue_timeout_and_cancel_leave_no_slot_or_waiter PASSED
tests/test_inference_router.py::test_free_slot_on_later_candidate_and_call_limits PASSED
tests/test_inference_router.py::test_router_releases_slots_and_tickets_on_every_exit PASSED
tests/test_inference_router.py::test_same_conversation_second_call_is_overloaded PASSED
tests/test_inference_router.py::test_routed_answer_keeps_identity_and_commits_once PASSED
tests/test_inference_router.py::test_provider_failure_never_completes_the_responsibility PASSED
tests/test_inference_router.py::test_one_thousand_randomized_calls_leak_nothing PASSED
tests/test_invariants.py::test_i1_identity_stable_across_restart PASSED
tests/test_invariants.py::test_i2_single_owner PASSED
tests/test_invariants.py::test_i3_checkpoint_before_effect PASSED
tests/test_invariants.py::test_i4_idempotent_effect PASSED
tests/test_invariants.py::test_i5_inbox_replay_and_dedup PASSED
tests/test_invariants.py::test_i6_authorization_durable PASSED
tests/test_invariants.py::test_i7_outcome_completeness PASSED
tests/test_lease_fencing.py::test_renew_after_takeover_raises_fenced_error PASSED
tests/test_lease_fencing.py::test_write_txn_keeps_original_exception PASSED
tests/test_lease_fencing.py::test_run_forever_exits_4_after_takeover PASSED
tests/test_lease_fencing.py::test_stale_owner_cannot_commit PASSED
tests/test_lease_fencing.py::test_stale_notification_rejected_then_recovered_once PASSED
tests/test_lifecycle.py::test_drain_keeps_lease_live_and_renewable PASSED
tests/test_lifecycle.py::test_release_fences_old_generation_without_successor PASSED
tests/test_lifecycle.py::test_expired_lease_refuses_renewal PASSED
tests/test_lifecycle.py::test_same_owner_reclaiming_draining_lease_bumps_generation PASSED
tests/test_lifecycle.py::test_stopped_supervisor_commits_nothing_more PASSED
tests/test_lifecycle.py::test_draining_refuses_new_work_before_it_persists PASSED
tests/test_lifecycle.py::test_cancel_leaves_event_pending_for_successor PASSED
tests/test_lifecycle.py::test_run_forever_drains_on_stop_and_releases PASSED
tests/test_lifecycle.py::test_v02_lease_table_migrates_in_place PASSED
tests/test_live_harness.py::test_local_target_requires_loopback_literal PASSED
tests/test_live_harness.py::test_cloud_needs_explicit_opt_in_every_variable_and_https PASSED
tests/test_live_harness.py::test_probe_requires_the_model_and_refuses_cleanly PASSED
tests/test_live_harness.py::test_smoke_exits_3_and_runs_nothing_when_the_server_is_down PASSED
tests/test_live_harness.py::test_observed_provider_records_latency_usage_and_structure_unchanged PASSED
tests/test_live_harness.py::test_observed_provider_times_cancellation_of_a_stalled_stream PASSED
tests/test_live_harness.py::test_reasoning_answer_commits_durably_and_never_posts PASSED
tests/test_live_harness.py::test_policy_suite_refuses_before_dispatch_and_settles_the_soft_path PASSED
tests/test_live_harness.py::test_auth_failure_is_terminal_and_leaks_no_key PASSED
tests/test_model_tracker.py::test_models_start_discovered_and_nothing_probes_before_demand PASSED
tests/test_model_tracker.py::test_transition_table_plans_and_wiring_are_validated PASSED
tests/test_model_tracker.py::test_concurrent_first_demand_loads_once PASSED
tests/test_model_tracker.py::test_ready_is_not_resident_until_a_token_streams PASSED
tests/test_model_tracker.py::test_unlisted_http_model_loads_only_through_the_endpoint_only_plan PASSED
tests/test_model_tracker.py::test_verify_ttl_reprobes_and_detects_external_eviction PASSED
tests/test_model_tracker.py::test_unavailable_http_endpoint_fails_after_three_plans_with_zero_requests PASSED
tests/test_model_tracker.py::test_cooldown_elapses_then_the_model_loads_again PASSED
tests/test_model_tracker.py::test_request_failures_never_suspect_the_model PASSED
tests/test_model_tracker.py::test_transport_failure_is_suspected_then_cleared_by_a_probe PASSED
tests/test_model_tracker.py::test_confirmed_crash_rematerializes_a_new_incarnation PASSED
tests/test_model_tracker.py::test_http_server_gone_is_suspected_then_crashed_then_failed PASSED
tests/test_model_tracker.py::test_crash_loop_stops_at_max_recoveries_and_success_resets PASSED
tests/test_model_tracker.py::test_cancel_while_waiting_for_a_load_costs_nothing_and_the_load_finishes PASSED
tests/test_model_tracker.py::test_operator_cancel_mid_call_is_terminal_and_leaves_the_model_healthy PASSED
tests/test_model_tracker.py::test_replacement_drains_the_active_call_and_serves_new_arrivals PASSED
tests/test_model_tracker.py::test_drain_deadline_cancels_the_old_call_and_reruns_it_on_the_successor PASSED
tests/test_model_tracker.py::test_arrival_during_replacement_without_wait_fails_over_without_an_attempt PASSED
tests/test_model_tracker.py::test_replacement_mid_load_is_judged_again_against_the_new_window PASSED
tests/test_model_tracker.py::test_replacement_that_turns_cloud_still_needs_the_egress_grant PASSED
tests/test_model_tracker.py::test_evicted_call_returning_late_never_commits_and_reruns_on_the_successor PASSED
tests/test_model_tracker.py::test_evicted_late_result_on_the_last_attempt_exhausts_without_a_successor_call PASSED
tests/test_model_tracker.py::test_deaf_call_finishing_inside_the_drain_window_commits_on_the_old_generation PASSED
tests/test_model_tracker.py::test_eviction_at_the_commit_boundary_discards_the_result PASSED
tests/test_model_tracker.py::test_seal_before_eviction_commits_and_eviction_is_a_no_op PASSED
tests/test_model_tracker.py::test_completion_and_eviction_race_linearizes PASSED
tests/test_model_tracker.py::test_invalid_successor_leaves_the_active_model_usable[negative queue depth] PASSED
tests/test_model_tracker.py::test_invalid_successor_leaves_the_active_model_usable[negative slots] PASSED
tests/test_model_tracker.py::test_invalid_successor_during_an_active_call_does_not_disturb_it PASSED
tests/test_model_tracker.py::test_failed_replacement_can_be_retried_with_a_valid_config PASSED
tests/test_model_tracker.py::test_exception_during_the_drain_still_installs_the_successor PASSED
tests/test_model_tracker.py::test_replacement_keeps_identity_and_conversation_and_resends_full_context PASSED
tests/test_model_tracker.py::test_restart_rebuilds_lifecycle_and_replays_without_provider_calls PASSED
tests/test_model_tracker.py::test_concurrent_calls_faults_and_replacements_leak_nothing PASSED
tests/test_openai_compat.py::test_sse_decoder_whole_stream PASSED
tests/test_openai_compat.py::test_sse_decoder_every_split_point_and_bytewise PASSED
tests/test_openai_compat.py::test_sse_decoder_rejects_bad_utf8_truncated_sequence_and_oversize PASSED
tests/test_openai_compat.py::test_sse_decoder_drops_event_cut_off_by_eof PASSED
tests/test_openai_compat.py::test_normal_completion_with_usage_and_wire_shape PASSED
tests/test_openai_compat.py::test_chunked_transfer_crlf_and_length_finish PASSED
tests/test_openai_compat.py::test_fragmented_writes_split_unicode_and_keepalives PASSED
tests/test_openai_compat.py::test_multiline_data_event_and_role_only_chunk PASSED
tests/test_openai_compat.py::test_two_simultaneous_calls_on_one_provider_keep_their_own_results PASSED
tests/test_openai_compat.py::test_empty_content_with_finish_is_a_valid_empty_answer PASSED
tests/test_openai_compat.py::test_missing_usage_yields_none_never_an_estimate PASSED
tests/test_openai_compat.py::test_malformed_usage_is_treated_as_missing[bad0] PASSED
tests/test_openai_compat.py::test_malformed_usage_is_treated_as_missing[bad1] PASSED
tests/test_openai_compat.py::test_malformed_usage_is_treated_as_missing[bad2] PASSED
tests/test_openai_compat.py::test_malformed_usage_is_treated_as_missing[bad3] PASSED
tests/test_openai_compat.py::test_malformed_usage_is_treated_as_missing[bad4] PASSED
tests/test_openai_compat.py::test_stream_usage_off_omits_stream_options PASSED
tests/test_openai_compat.py::test_malformed_or_truncated_streams_interrupt[reply0-before \\[DONE\\]] PASSED
tests/test_openai_compat.py::test_malformed_or_truncated_streams_interrupt[reply1-before \\[DONE\\]] PASSED
tests/test_openai_compat.py::test_malformed_or_truncated_streams_interrupt[reply2-before \\[DONE\\]] PASSED
tests/test_openai_compat.py::test_malformed_or_truncated_streams_interrupt[reply3-without a finish reason] PASSED
tests/test_openai_compat.py::test_malformed_or_truncated_streams_interrupt[reply4-undecodable] PASSED
tests/test_openai_compat.py::test_malformed_or_truncated_streams_interrupt[reply5-no choices] PASSED
tests/test_openai_compat.py::test_malformed_or_truncated_streams_interrupt[reply6-content_filter] PASSED
tests/test_openai_compat.py::test_malformed_or_truncated_streams_interrupt[reply7-failed] PASSED
tests/test_openai_compat.py::test_malformed_or_truncated_streams_interrupt[reply8-not an event] PASSED
tests/test_openai_compat.py::test_malformed_or_truncated_streams_interrupt[reply9-UTF 8] PASSED
tests/test_openai_compat.py::test_stream_error_object_and_tool_calls PASSED
tests/test_openai_compat.py::test_premature_disconnect_mid_stream_keeps_no_partial_result PASSED
tests/test_openai_compat.py::test_status_mapping[401-AuthFailed] PASSED
tests/test_openai_compat.py::test_status_mapping[403-AuthFailed] PASSED
tests/test_openai_compat.py::test_status_mapping[500-ProviderUnavailable] PASSED
tests/test_openai_compat.py::test_status_mapping[502-ProviderUnavailable] PASSED
tests/test_openai_compat.py::test_status_mapping[503-ProviderUnavailable] PASSED
tests/test_openai_compat.py::test_status_mapping[408-Timeout] PASSED
tests/test_openai_compat.py::test_status_mapping[400-InvalidRequest] PASSED
tests/test_openai_compat.py::test_status_mapping[404-InvalidRequest] PASSED
tests/test_openai_compat.py::test_rate_limit_retry_after[headers0-7.0] PASSED
tests/test_openai_compat.py::test_rate_limit_retry_after[headers1-1.5] PASSED
tests/test_openai_compat.py::test_rate_limit_retry_after[headers2-5.0] PASSED
tests/test_openai_compat.py::test_rate_limit_retry_after[headers3-300.0] PASSED
tests/test_openai_compat.py::test_rate_limit_retry_after_http_date PASSED
tests/test_openai_compat.py::test_redirect_is_refused_not_followed PASSED
tests/test_openai_compat.py::test_connection_refused_is_unavailable PASSED
tests/test_openai_compat.py::test_cancel_during_stalled_socket_read PASSED
tests/test_openai_compat.py::test_cancel_while_waiting_for_response_headers PASSED
tests/test_openai_compat.py::test_deadline_expires_during_stalled_read PASSED
tests/test_openai_compat.py::test_idle_stall_within_deadline_interrupts PASSED
tests/test_openai_compat.py::test_cancel_wins_over_expired_deadline_and_nothing_is_sent PASSED
tests/test_openai_compat.py::test_close_abandons_stream_and_closes_socket PASSED
tests/test_openai_compat.py::test_generate_refuses_before_dispatch PASSED
tests/test_openai_compat.py::test_locality_derives_from_validated_endpoint[http://127.0.0.1:30000/v1-Locality.LOCAL] PASSED
tests/test_openai_compat.py::test_locality_derives_from_validated_endpoint[http://127.8.9.10:1234/v1-Locality.LOCAL] PASSED
tests/test_openai_compat.py::test_locality_derives_from_validated_endpoint[http://[::1]:8080/v1-Locality.LOCAL] PASSED
tests/test_openai_compat.py::test_locality_derives_from_validated_endpoint[http://[::ffff:127.0.0.1]:8080/v1-Locality.LOCAL] PASSED
tests/test_openai_compat.py::test_locality_derives_from_validated_endpoint[https://127.0.0.1/v1-Locality.LOCAL] PASSED
tests/test_openai_compat.py::test_locality_derives_from_validated_endpoint[https://api.openai.com/v1-Locality.CLOUD] PASSED
tests/test_openai_compat.py::test_locality_derives_from_validated_endpoint[https://10.0.0.5:30000/v1-Locality.CLOUD] PASSED
tests/test_openai_compat.py::test_locality_derives_from_validated_endpoint[https://127.0.0.1.nip.io/v1-Locality.CLOUD] PASSED
tests/test_openai_compat.py::test_endpoint_rejections[http://localhost:1234/v1-localhost] PASSED
tests/test_openai_compat.py::test_endpoint_rejections[http://api.example.com/v1-requires https] PASSED
tests/test_openai_compat.py::test_endpoint_rejections[http://10.0.0.5:30000/v1-requires https] PASSED
tests/test_openai_compat.py::test_endpoint_rejections[http://192.168.1.2/v1-requires https] PASSED
tests/test_openai_compat.py::test_endpoint_rejections[https://user:pw@api.example.com/v1-credentials] PASSED
tests/test_openai_compat.py::test_endpoint_rejections[ftp://127.0.0.1/v1-scheme] PASSED
tests/test_openai_compat.py::test_endpoint_rejections[https://api.example.com/v1?key=x-query] PASSED
tests/test_openai_compat.py::test_locality_label_cannot_be_supplied PASSED
tests/test_openai_compat.py::test_key_is_sent_on_the_wire_and_redacted_everywhere_else PASSED
tests/test_openai_compat.py::test_config_fingerprint_tracks_key_endpoint_and_model PASSED
tests/test_openai_compat.py::test_health_ok_degraded_down PASSED
tests/test_openai_compat.py::test_router_commits_http_answer_and_settles_reported_usage PASSED
tests/test_openai_compat.py::test_missing_usage_through_router_charges_full_reservation PASSED
tests/test_openai_compat.py::test_failed_stream_commits_no_partial_text_and_falls_back PASSED
tests/test_openai_compat.py::test_failed_only_provider_leaves_call_pending_with_no_message PASSED
tests/test_openai_compat.py::test_router_falls_back_from_refused_local_provider PASSED
tests/test_openai_compat.py::test_cloud_http_provider_needs_durable_grant PASSED
tests/test_openai_compat.py::test_auth_failure_records_fingerprint_not_key PASSED
tests/test_openai_compat.py::test_rate_limit_from_http_opens_circuit PASSED
tests/test_openai_compat.py::test_crash_points_recover_with_http_provider[E1_before_reserve] PASSED
tests/test_openai_compat.py::test_crash_points_recover_with_http_provider[E2_after_reserve] PASSED
tests/test_openai_compat.py::test_crash_points_recover_with_http_provider[E3_after_provider] PASSED
tests/test_openai_compat.py::test_crash_points_recover_with_http_provider[E4_after_commit] PASSED
tests/test_recovery.py::test_a_crash_before_intent PASSED
tests/test_recovery.py::test_b_crash_after_intent_before_dispatch PASSED
tests/test_recovery.py::test_c_crash_after_remote_before_journal PASSED
tests/test_recovery.py::test_d_crash_after_journal_done PASSED
tests/test_recovery.py::test_e_two_outstanding_responsibilities PASSED
tests/test_recovery.py::test_f_two_concurrent_supervisors PASSED
tests/test_recovery.py::test_g_stale_worker_cannot_commit PASSED
tests/test_recovery.py::test_h_ambiguous_blocks_and_escalates PASSED
tests/test_recovery.py::test_i_model_replacement_keeps_identity PASSED
tests/test_recovery.py::test_delayed_remote_visibility PASSED
tests/test_recovery.py::test_stale_external_effect_rejected_by_destination PASSED
tests/test_recovery.py::test_authorization_revocation_survives_restart PASSED
tests/test_recovery.py::test_real_subprocess_kill_then_recover PASSED
tests/test_takeover.py::test_stale_owner_exits_and_successor_recovers_after_sigkill PASSED
365 passed
```

All 356 tests that predate step 7 run unchanged; step 7 adds 9 deterministic harness tests. `uv run ruff check .` reports no findings.
