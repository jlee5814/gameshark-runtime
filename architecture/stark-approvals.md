# Stark acts: chips and operator approval (Phase 5A design)

Status: design, with step 2 of the plan implemented against a loopback receiver only
(see Step 2 as built). Step 1 exists as two open pull requests by another author, #55
and #56. No shipped command carries a chip, and every shipped command still reads from
GitHub with `GET` and writes to no external service. The section Decisions for the
operator lists what must be settled before step 4.

Stark watches and speaks. He cannot act: a failed check reaches the feed, and the
operator still opens a browser to rerun it. This design gives Stark a first way to change
something outside the runtime without letting anything but the operator decide that he
may. It reuses the kernel as it stands. The effect journal, durable grants, the fenced
lease, and the presence guard already exist; what is missing is the layer between an
update and an effect, where a person says yes.

## The answer first

Four parts, each small.

1. **A chip is a typed action with a declared contract.** It names the capability it
   needs, the parameters it takes, the destination's guarantees (the `Contract` of
   `sims/webhook.py`: does it deduplicate, does it answer a lookup), and how to undo it.
   Chips are code in this repository. They are never data, and never model output.
2. **A slot is a durable grant.** A chip does nothing until the operator slots it, which
   writes a row through the existing `GrantStore`. Removing it is a revocation, checked
   at dispatch and kept across restarts (I6). No chip is slotted by default.
3. **A proposal is one request to use a slotted chip once.** A deterministic rule files
   it from the durable update that prompted it, keyed by that update, so a restart or a
   replayed delivery files nothing more. The first rule: a `ci_failure` update proposes
   rerunning that failed job. The model cannot file one.
4. **Approval is one fenced decision, made where Stark is.** The surface that holds
   presence sends approve or decline for one proposal. An approved proposal runs once
   through the effect journal, and its outcome returns to the feed as an update.

Everything else is deferred: actions the model proposes, free text written in the
operator's name, standing approvals, and approval from a sleeping phone.

## What already exists

| Need | Where it is today |
|---|---|
| Intent before effect, outcome after, reconcile by probe | `gameshark/effects.py`, `EffectJournal.perform_once` |
| A capability checked at dispatch, revocation that survives restart | `gameshark/authz.py`, `Supervisor._emit_for` |
| A retryable outage that is not ambiguity | `EffectUnavailable`, `EventRouter` |
| A write over real HTTP with an idempotency key and a fence header | `sims/webhook.py`, 46 cases in `tests/test_webhook_effect.py` |
| A decision only the holder of presence may make, never during a jack | `AttentionStore.announce` (Phase 4.5A, PR #53) |
| A place every surface already reads | the feed (Phase 4.5A) |

Two gaps in the README's Open work become blocking once a real write exists:

- A blocked effect stays blocked. There is no operator workflow to resolve one.
- A destination that refuses forever has no dead letter path; the event retries without
  end.

Both are closed by #55 (`stark effects resolve KEY --landed | --retry | --abandon`, and
a `dead_letter` state after a definitive or repeated refusal) and #56 (a revoked grant
dead-letters without sending). They are step 1 of the plan. Step 2 is built on top of
them and follows their journal states instead of inventing its own.

## Invariants

- **A1. No approval, no effect.** Only an approve decision moves a proposal toward the
  journal. `approved` becomes `running` in one fenced transaction, and the chips adapter
  journals an intent only for a proposal it reads as approved and running. A crash
  between the two leaves `running` with no intent, which the next pump dispatches.
- **A2. One decision.** A proposal is decided at most once. A resend of the same
  `op_id` returns the first answer. A different decision afterward is refused.
- **A3. Only where Stark is.** A decision is accepted only from the surface that holds
  presence, at the current presence generation, with no jack open. A ghost surface may
  read proposals and cannot decide them.
- **A4. What was approved is what runs.** A proposal's parameters never change after
  it is filed. The decision carries the digest of what the surface displayed; a digest
  that does not match is refused.
- **A5. Approval is perishable.** An undecided proposal expires. An approved one is
  checked against the world at dispatch (is the job still failed, on the same attempt);
  when the world has moved on, nothing is sent and the proposal ends `stale`.
- **A6. Revocation wins.** Removing a chip between approval and dispatch stops the
  effect. The existing dispatch time grant check enforces it.
- **A7. At most once per proposal.** The effect key derives from the proposal id. What
  the runtime can promise beyond that depends on the chip's declared contract, exactly
  as the journal documents. An unknown outcome blocks and tells the operator. The
  runtime never guesses.
- **A8. No stranger's text in the decision.** The line a surface shows or speaks for a
  proposal is composed by the runtime from typed fields. Proposals never enter the
  conversation and no model reads them.
- **A9. Nothing standing.** Each use is approved on its own. An always allow switch is
  out of scope.

## States

| State | Meaning | Leaves by |
|---|---|---|
| `proposed` | waiting for the operator | approve, decline, expiry, withdrawal |
| `declined` | the operator said no | terminal |
| `expired` | nobody decided in time | terminal |
| `withdrawn` | the chip was removed or the prompting update no longer applies | terminal |
| `approved` | decided yes; not yet journaled | dispatch |
| `stale` | approved, but the world changed before dispatch; nothing sent | terminal |
| `running` | on its way through the journal, which owns it now | journal outcome |
| `blocked` | the outcome is unknown; waits for the operator | `stark effects resolve` |
| `dead_letter` | refused by the destination, or its slot was revoked; nothing landed | `stark effects resolve` |
| `done` | the effect landed once; external id recorded | terminal |
| `abandoned` | the operator resolved it as never to be sent | terminal |

After approval the journal is the authority and the proposal only follows it. An effect
row that is pending or absent is tried; `done` ends the proposal; `blocked` and
`dead_letter` wait for the operator's resolve, where `--landed` ends it done, `--retry`
returns the effect to pending, and `--abandon` ends it. Where the receiver neither
deduplicates nor answers a lookup, a retried effect blocks again: the journal still
cannot know, and only `--landed` or `--abandon` ends it.

Recovery follows the journal too. On start the supervisor reconciles pending chip
effects like any other, and a proposal found `approved` is dispatched or ends `stale`.

## Crash matrix

| Crash | State on disk | On restart |
|---|---|---|
| after the proposal row commits | `proposed` | offered again; nothing sent |
| `P_after_decision`: the decision committed | `approved` | precondition check, then dispatch |
| `P_after_running`: marked running, no intent yet | `running`, no effect row | dispatch |
| journal point B, after intent | `running`, effect `pending` | probe, then adopt or send |
| journal point C, after the remote call | `running`, effect `pending` | probe finds it; adopt, do not send |
| journal point D, after done | `running`, effect `done` | mark `done` |

Points B to D are the cases `tests/test_webhook_effect.py` already kills with `SIGKILL`
over HTTP. Step 2 reruns all five with a proposal on top.

## The first real chip

Three candidates, judged on what a wrong or duplicated use costs.

| Chip | Effect | Undo | Lookup | Words in the operator's name |
|---|---|---|---|---|
| `ci.rerun` | rerun one failed job | cancel the run | the run's attempt number | none |
| `pr.comment` | post a comment on the pull request | delete the comment | list comments for a marker | yes |
| none yet | loopback fixture only | n/a | n/a | n/a |

`ci.rerun` is the recommendation. It is bounded, it says nothing in public, a duplicate
costs compute and not reputation, and it answers the update Stark already speaks.

What is known about the destination, with evidence tags as in `inference-router.md`:

- **DOCUMENTED** (GitHub REST, workflow runs, read 2026-12-07): `POST
  /repos/{owner}/{repo}/actions/jobs/{job_id}/rerun` reruns a job and its dependents and
  answers 201. A fine grained token needs the Actions repository permission with write
  access; a classic token needs the `repo` scope. A workflow run carries `run_attempt`.
- **DOCUMENTED** (GitHub REST, check runs): write access to checks is for GitHub Apps
  only. This design therefore reruns through the Actions endpoint, not the checks API.
- **INFERRED, to verify in step 4**: for a check produced by Actions, the check run id
  is the job id. A rerun while the job is already queued is refused. The attempt number
  read after a 201 already reflects the rerun.

The contract follows from the last line. If the attempt number reads its own writes,
`ci.rerun` is `dedups=no, lookup=yes`: exactly once after an interrupted delivery. If it
lags, the same contract duplicates, which here means one wasted rerun. If no lookup can
be trusted, it is `dedups=no, lookup=no`: at most once, and an interrupted delivery
blocks for the operator. Step 4 measures which, against a scratch repository, before the
chip may be slotted anywhere else.

The write token is separate from the read token. The monitor keeps a token that can
only read; the chip reads its own from a different variable, scoped to the repositories
the operator names. `GitHubClient` stays `GET` only by construction; the chip gets its
own small client with one `POST` and nothing else.

## Wire contract (proposed)

`features` gains `chips`. A surface that does not know it sees no change.

| Command | Fields | Answer |
|---|---|---|
| `proposals` | none | `{open, items}` |
| `proposal_decide` | `op_id`, `id`, `decision` (`approve` or `decline`), `digest`, `presence_gen` | `{id, state, replayed}` |

A proposal item: `id`, `chip`, `update_id`, `repo`, `pr`, `title`, `detail`, `undo`,
`digest`, `state`, `created`, `expires`, `outcome`. `title` and `detail` are composed by
the runtime (`Rerun the failed job test`, `widget #42`). A `proposals` push follows the
`feed` push in each pump. The snapshot carries `proposals: {open}`.

Errors: `stale_presence` (not the holder), `handoff_open`, `already_decided`,
`expired`, `changed` (digest mismatch), `unknown_proposal`, `fenced`, `draining`.

A proposal does not interrupt on its own. It rides the update that prompted it: the
spoken line is unchanged, and the surface draws Approve and Decline on that update's
row. The outcome arrives as a normal priority update (`Reran test on widget #42`), or an
urgent one when it ends `blocked`.

Operator CLI: `stark chip list`, `stark chip slot ci.rerun --repo owner/name`,
`stark chip unslot ci.rerun`, `stark proposals`, `stark approve ID`, `stark decline ID`,
`stark effects resolve KEY --landed | --retry | --abandon` (the last one is #55's).

## Threats

| Threat | Answer |
|---|---|
| A check name or a comment steers the decision | A8: typed fields only; the check name is shown as data, the same as in today's feed |
| The operator approves one thing and another runs | A4: immutable parameters and a digest |
| An old or replayed approval | A2, A3, A5: one decision, current presence generation, expiry |
| A lost phone | It approves only while Stark is jacked in there; `stark devices revoke` ends that. A chip may also be marked Mac only |
| A leaked write token | Separate from the read token, one permission, named repositories only |
| Approval fatigue | A9; proposals expire; under Quiet they wait without a sound |
| A model finds a way to act | It cannot file or read a proposal, and rule R5 already ties any effect built from model output to a committed call |

## Plan

Each step is one pull request with its tests, as the router was built.

0. This document.
1. **Kernel gaps.** Resolve a blocked effect from the CLI, with the operator stating
   what happened. A dead letter state for a destination that refuses forever. Open as
   #55 and #56.
2. **Proposals in the runtime.** Tables `proposals` and `proposal_ops`,
   `gameshark/approvals.py`, a chip registry, and a fixture chip over the loopback
   webhook. Unit tests for every refusal, the crash matrix with `SIGKILL`, and seeded
   random histories checked against A1 to A7 after every step. No real destination.
   Built; see below.
3. **Wire and CLI.** The two commands, the push, the snapshot field, and the CLI, with
   headless Mac and phone clients, as the feed's gateway tests use (PR #53).
4. **`ci.rerun`.** The one `POST`, its contract measured in the opt in live harness
   (`prototype/live/`) against a scratch repository. The README's table of what reaches
   the outside world changes in this step and no earlier.
5. **Surfaces.** StarkKit, then Approve and Decline on the feed row in both apps.
6. **Acceptance** on the Mac and the iPhone.

Steps 1 to 3 change nothing the outside world can see. The first external write is
step 4, and it needs the decisions below.

## Step 2 as built

| Module | Contents |
|---|---|
| `gameshark/chips.py` | the `Chip` protocol, `ChipRegistry`, `cap`, `digest`, `effect_key`, and `ChipsAdapter`, the only path from a proposal to the journal |
| `gameshark/approvals.py` | `ApprovalStore`: `slot`, `unslot`, `propose`, `sweep`, `decide`, `decide_as_operator`, `tick`, `pump`; `Rule`; `ProposalError` |
| `gameshark/store.py` | tables `proposals` and `proposal_ops` |
| `gameshark/supervisor.py` | `enable_chips`, `pump_proposals` |
| `sims/webhook_chip.py` | `webhook.notify`, a chip over the loopback webhook contract. No shipped command registers it |

What differs from the first draft of this document, and why:

- Proposals are filed by an idempotent sweep over the feed's rows, keyed by the update,
  not inside the update's own transaction. The update is durable first, the proposal is
  a function of it, and the feed's insert stays untouched.
- A slot is not retroactive. Only updates newer than the slot prompt a proposal.
- Proposals are their own durable queue. They do not pass through the inbox, and an
  event addressed to the chips adapter is refused.
- The post approval states are the journal's (`blocked`, `dead_letter`, `abandoned`)
  because #55 and #56 define them.

Tests, `tests/test_proposals.py` (95): slots and filing; one delivery after approval
and none before, not even a lookup; decline; resend and reuse of an operation id; ghost
surface, stale generation, and an open jack; the digest; expiry at the decision and at
the pump; a precondition that fails or cannot answer; unslot and bare revocation before
and after the intent; outage, lost answer, unknowable outcome, definitive and repeated
refusal, each with the operator's resolve; the adapter refusing anything not approved;
a process without the chip; a stale owner; five crash points in process across three
receiver contracts and under real `SIGKILL`; and 30 seeded random histories checked
against A1 to A7 after every step, with a coverage test so a quiet generator fails.

Mutation check by hand, not committed: 16 edits, each removing one guard. 15 were
caught. The survivor skips the pump's own check for a blocked effect, and the journal
refuses that dispatch anyway, so the behavior is the same.

Not built in step 2: any wire command, any CLI, any surface, any rule in a shipped
command, and any chip that reaches a real service. An approved proposal waits forever
in a process that does not carry its chip; nothing times it out.

## Success criteria

- No test, at any crash point or in any random history, produces an effect without a
  proposal in `approved` at the moment its intent was journaled.
- A ghost surface, a stale generation, an open jack, an expired proposal, a changed
  digest, and a removed chip are each refused, and each refusal sends nothing.
- When the declared contract is honored, an approved proposal lands exactly once across
  a `SIGKILL` at every point. A lagging lookup produces the documented duplicate, and a
  test pins it.
- A blocked proposal can be resolved by the operator and never resolves itself.
- The read path is unchanged: `GitHubClient` still has no write primitive.

## Opportunity cost

Building this displaces the other three items of the second review: the glance view,
Jack In as a place, and the two tier brain. It also displaces APNs, which is why a
sleeping phone hears nothing.

The case for going first: it is the only one of the four that exercises the thesis of
the repository. The journal was built for mutating effects and has never carried a real
one. The other three are presentation or routing, and two of them need eyes on a device
for every iteration, which this session cannot supply.

The cost beyond time is permanent. The repository stops being read only: the README's
strongest sentence gains a qualifier, a write token exists on the operator's machine,
and a paired phone becomes a device that can change something. Steps 1 to 3 spend none
of that. If the answer to the first decision below is not yet, the work through step 3
still closes two listed gaps and leaves a tested approval path waiting for a chip.

## Decisions for the operator

Defaults are what gets built if nothing is said.

1. **The first real chip.** `ci.rerun` (default), `pr.comment`, or none until later.
2. **Who may approve.** The surface holding Stark, Mac or phone (default), or the Mac
   only. Separately, whether `stark approve` on the CLI counts (default yes; the CLI
   already slots chips and revokes devices).
3. **Expiry.** 30 minutes undecided (default). The feed's interruption window is 15.
4. **Interruption.** A proposal rides its update and never interrupts alone (default).
5. **Scope of a slot.** Per repository (default), or per watched pull request.
