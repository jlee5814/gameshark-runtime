# GameShark Runtime

A clean room research runtime for persistent agents. An agent named Stark holds durable
responsibilities, survives process death, and resumes work across restarts without losing
a commitment or duplicating an externally observable effect. It runs on one host and
keeps all durable truth in one SQLite file. Its recovery claims are tested by sending
`SIGKILL` to real processes and recovering from the file alone.

## Three layers

The repository is one runtime with two layers built on top of it. Each layer depends only
on the ones above it in this table, and the first never consults a model.

| Layer | What it owns | Determinism | Code |
|---|---|---|---|
| 1. Runtime kernel | identity, the fenced ownership lease, the checkpoint before effect journal, the durable inbox, responsibilities, graceful drain | Fully deterministic. Every transition is one fenced SQLite transaction. No model, no network in tests, an injectable clock | `prototype/gameshark/` (`lease.py`, `effects.py`, `events.py`, `supervisor.py`, `lifecycle.py`) |
| 2. Inference router | model calls as journaled, budgeted, fenced work: provider contract, routing and egress policy, budget ledger, model lifecycle, executor | The control path is deterministic and tested without a model. The text is whatever the model returns; it commits as data and is never parsed into a command | `prototype/gameshark/inference/` |
| 3. Companion | the presence lease and the two phase Jack In handoff, the typed surface gateway, and what rides on them: chat, persona, memory, voice, loadout | The protocol is deterministic and fuzzed. The apps are thin, replaceable views that hold no agent state | `prototype/gameshark/presence.py`, `gateway.py`, `net_gateway.py`, `surface_api.py`; `mac/StarkMac`, `ios/StarkPocket` |

Read the layers in order. The kernel is the thesis: fenced leases, a journal that records
intent before any effect, and crash recovery as a pure function of the database. The
router applies the same journal shape to model calls, so Stark can switch models without
any model owning his identity or history. The companion applies the same fencing to
surfaces: one surface at a time is Stark's body, under a monotonic generation, and a
surface that lost presence can render but can no longer write. StarkMac and Stark Pocket
exist to exercise that protocol on real devices. A different front end could replace
either without touching the runtime.

## What reaches the outside world

| Path | Behavior |
|---|---|
| GitHub | `GET` only. The client has no write primitive; tested on the wire and in source |
| Inference | `stark run` sends the conversation to the one endpoint you name. A loopback IP literal is local; any other host must use HTTPS and counts as cloud. Cloud needs a durable `inference.cloud` grant, and Stark's conversation is local only by default, so a dead local model is never a reason to send context out |
| Surfaces | An authenticated Unix socket by default. `--lan` and `--tailscale` add pinned TLS 1.3 listeners for paired devices; both are off unless asked for |
| Writes | No shipped command writes to an external service. The journal's write path is proven against local destinations only: SQLite mocks and a loopback HTTP receiver |

`stark run` needs a model: `--inference-url`, or `--fake-model` for the deterministic demo
model. Nothing else in the runtime calls one.

## Status

| Version | Scope | State | Evidence |
|---|---|---|---|
| v0.1 | kernel: durable identity, fenced lease, effect journal, durable inbox, crash recovery | implemented | CI: invariants I1 to I7, crash points A to D, real subprocess kills |
| v0.2 | a `stark` daemon and CLI that monitor real GitHub pull requests, read only | implemented | CI, plus two live soaks against GitHub on 2026-10-14. Design: [github-monitor.md](architecture/github-monitor.md) |
| v0.3 | inference router: one OpenAI compatible provider contract (SGLang, MLX, LM Studio, cloud), capability and budget admission, a fenced inference journal, model lifecycle tracking, drain then fence handoff | implemented, steps 0 to 7 | CI against a loopback SSE fixture and a fake provider; live runs against local SGLang on 2026-10-15. The cloud path is CI tested and has never run live. Design: [inference-router.md](architecture/inference-router.md) |
| v0.4 | Stark companion: fenced presence, two phase Jack In, StarkMac, Stark Pocket | in progress; phases below | CI for the runtime side; hand acceptance on a physical iPhone for the device side. Design: [stark-companion.md](architecture/stark-companion.md) |
| v0.5 | chips and operator approval: Stark's first write to an external service, one approved action at a time | design, with the runtime's approval path built against a loopback receiver; no shipped command carries a chip | tests, not yet run in CI: invariants A1 to A7, five crash points, real subprocess kills, seeded random histories. Design: [stark-approvals.md](architecture/stark-approvals.md) |

v0.4 by phase. Automated means the runtime behavior runs in CI. Accepted by hand means one
recorded run on StarkMac and a physical iPhone for the listed scenarios, which is an
observation, not a reliability claim.

| Phase | What | Automated | Accepted by hand | Open |
|---|---|---|---|---|
| core | presence lease, Jack In and Jack Out, Unix and TLS gateways, device pairing | yes, plus seeded fuzz of the state machine and of the wire protocol | yes ([StarkMac](mac/StarkMac/README.md), [Stark Pocket](ios/StarkPocket/README.md)) | none known |
| 4.1 | replies from a real model through the v0.3 router, with visible waiting, failure, and retry states | yes, including 429, 5xx, cut streams, and local to cloud failover at the surface | yes ([record](ios/StarkPocket/README.md)) | none known |
| 4.2 | saved memory with its own budget; correct and forget | yes | yes ([stark-memory.md](architecture/stark-memory.md)) | none known |
| 4.3A | runtime owned, versioned persona | yes | yes ([stark-persona.md](architecture/stark-persona.md)) | none known |
| 4.3B | Stark reads new replies aloud on the surface he is present on | state machines only | yes ([2026-10-18](architecture/stark-voice-output.md#phase-43b-acceptance-physical-iphone-and-starkmac-2026-10-18)) | one silent first relaunch of StarkMac, not reproduced |
| 4.3C | hold to speak, on device transcript, Send or Insert | state machines only | yes ([2026-10-19](architecture/stark-voice-input.md#phase-43c-acceptance-physical-iphone-and-starkmac-2026-10-19), [retest 2026-10-20](architecture/stark-voice-input.md#phase-43c-retest-physical-iphone-and-starkmac-2026-10-20)) | several steps not verified on hardware; two observations |
| 4.4B | gym loadout (cap and earbuds), a costume the runtime owns | yes | yes ([2026-10-23](architecture/stark-avatar-loadout.md#phase-44b-acceptance-physical-iphone-and-starkmac-2026-10-23-to-2026-10-24)) | none known |

## Guarantees and where they stop

| Property | Holds | Rests on | Stops at |
|---|---|---|---|
| Local state commits exactly once; a stale owner commits nothing | yes | every durable write guarded by the lease generation inside its own transaction | one host, one SQLite file. No distributed lease |
| An external effect lands exactly once | depends on the destination | the destination deduplicates by operation key, or answers a lookup that reads its own writes | a destination with neither: the runtime blocks and escalates instead of guessing. A lookup that lags, with no deduplication, duplicates |
| A blocked or dead-lettered effect changes only by an operator resolve | yes | one fenced transaction records the lease owner, the time, the choice, and the note with the new state | a stale generation commits nothing. The same choice again is a no-op; a conflicting choice is refused. An ambiguous outcome is never dead-lettered |
| A stale owner produces no external effect | only where the destination enforces the fence | a fence carried on every request | a destination that ignores it |
| A model answer commits at most once | yes | the inference journal: reserve, then commit in one fenced transaction | execution is at least once; billing is not exactly once |
| One surface at a time acts as Stark | yes | the presence generation checked in the same transaction as each surface write | the surface protocol; it says nothing about what an app renders |

The destination rows are tested, limits included: the suite pins the duplicate and the
false block as documented outcomes, over real HTTP, with `SIGKILL` after the 2xx and while
the request is in flight. A blocked or dead-lettered effect is resolved with
`stark effects resolve` (`--landed`, `--retry`, `--abandon`); a kill during that
transaction leaves either the old row or the new one. A destination that refuses
dead-letters instead of retrying forever. A required grant that is revoked at the
dispatch read dead-letters the same way, and that read sends nothing: not on the live
path, and not on recovery after `SIGKILL`. Re-granting leaves the row dead.
`--retry` after the re-grant dispatches once under the same operation key.
`--landed` and `--abandon` send nothing. A revocation that commits only after a read
that found the grant effective is not pulled back from the call that read authorized.
Ambiguity still blocks. See
[Effects over HTTP](prototype/README.md#effects-over-http-the-failure-boundary).

## Open work

Reliability gaps come before new companion features. Known and unresolved:

- 4.3B: the silent first relaunch of StarkMac is unexplained.
- 4.3C: several voice input steps were never verified on hardware, and two observations
  stay open. Device audio has no automated coverage beyond its state machines.
- Cloud inference has never run live. Egress gating, auth redaction, and budgets are CI
  tested only.
- A transient destination failure retries for as long as it lasts. Dead letter is for a
  rejection or a revoked required grant, not for an outage. A `github.read` revocation
  pauses the monitor instead: polling stops and the responsibility stays active.
- Single host. Lease takeover is tested between processes on one machine.

## Run

```sh
make check                 # ruff and the full runtime suite (real subprocess kills)
make doctor                # read only preflight: host, database, token, model endpoint
make critical              # the crash, fencing, and handoff core in under a minute

cd prototype
uv run stark watch owner/repo#123          # assign once (token: GITHUB_TOKEN or gh)
uv run stark run --notify --inference-url http://127.0.0.1:30000/v1 --model <name>
                                           # serve across restarts; --fake-model for a demo
uv run stark feed                          # unread updates
uv run stark doctor --inference-url http://127.0.0.1:30000/v1 --model <name>
uv run stark effects list --blocked
uv run stark effects resolve <op_key> --landed|--retry|--abandon --note "why"

uv run python demo.py                      # v0.1 durable core demo (real SIGKILL)
uv run python demo_v2.py                   # v0.2 PR monitoring across a restart and a revoke

make mac-app                               # StarkMac.app; open it while `run` serves
make mac-demo                              # the StarkMac acceptance checks
```

`uv run python stark.py ...` still works and is the same CLI. `make help` lists every
target.

## Layout

- `prototype/`: the Python runtime (3.12+, SQLite, pytest) and its own
  [README](prototype/README.md) with schema, state machines, the invariant to test
  matrix, and what is proven against what is assumed. Start here.
- `architecture/`: the designs. Kernel: [supervisor](architecture/agent-supervisor.md),
  [lifecycle](architecture/agent-lifecycle.md),
  [continuity invariants](architecture/continuity-invariants.md). Router:
  [inference-router.md](architecture/inference-router.md). Companion:
  [stark-companion.md](architecture/stark-companion.md) and the phase documents linked
  above. Translations from the systems studied:
  [Discord](architecture/discord-to-gameshark.md),
  [Bionic](architecture/bionic-to-gameshark.md).
- `mac/StarkMac`, `ios/StarkPocket`: the two surfaces, in Swift.
- `research/`: the read only analysis behind the design, with evidence and confidence
  levels: [Discord](research/discord/deep-analysis.md),
  [Bionic (LM Studio)](research/bionic/deep-analysis.md),
  [companions](research/companions/analysis.md).
- `Makefile`, [CHANGELOG.md](CHANGELOG.md).

## Scope and ethics

The reverse engineering work was read only against locally installed, authorized software.
No proprietary third party code is included in this repository. All runtime code is
original.
