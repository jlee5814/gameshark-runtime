# Stark speaks up: the feed on every surface and an attention budget (Phase 4.5A)

Status: the runtime half is implemented and tested. The client half is written in
StarkKit (decode, the claim, the spoken line) and tested against a fake runtime and the
real one, but it is off until an app turns it on: StarkMac and Stark Pocket draw no feed
and never claim, so they behave as before. Nothing here has been accepted by hand on a
device.

## Goal

Until this phase Stark answered and never began. His updates (a failed check, a change
request, a review) reached only the terminal feed and a macOS banner, and a phone never
saw them. Now every surface receives the feed, and the surface that is Stark's body may
speak up for the updates that deserve it, once, without becoming a nuisance.

The runtime owns three decisions, so every surface agrees and no surface can get them
wrong alone:

1. whether an update may interrupt at all (priority against the operator's mode),
2. which surface may interrupt (the one holding presence, with no jack open),
3. whether the interruption already happened (a durable claim, made once).

A surface owns only how the interruption looks and sounds.

## Invariants

- N1 an update interrupts at most once, on any device, across reconnects, handoffs, and
  restarts.
- N2 only the surface that holds presence may claim an interruption, and never while a
  jack is open.
- N3 quiet wins: under quiet nothing new may interrupt and nothing already waiting is
  claimed, whatever its priority.
- N4 nothing is lost to any of this: every update stays unread in the feed until the
  operator acknowledges it.
- N5 a stale update never interrupts: the offer lapses 15 minutes after the update
  arrived, so a surface that connects hours later shows a count, not a recital.

## Priority and mode

Priority is a pure function of the update's kind. `classify.py` has already dropped what
is not worth showing (bots, acknowledgements, the operator's own activity).

| Priority | Kinds | Meaning |
|---|---|---|
| urgent | `ci_failure`, `change_request`, `system` | something broke, or blocks Stark |
| normal | every other kind that reaches the feed | worth knowing, not worth interrupting |

The operator's mode is durable, one row per identity.

| Mode | May interrupt |
|---|---|
| `all` | every update |
| `urgent` (default) | urgent updates; the rest wait in the feed |
| `quiet` | nothing |

A timed quiet (`quiet_for_s`, up to seven days) lays a deadline over the standing mode
and ends on schedule across restarts, because the deadline is an absolute time. Setting
a mode ends a timed quiet.

The decision is made once, inside the transaction that inserts the update, and stored on
its row with the time its offer lapses. A delivery replayed by recovery is a no op and
keeps the first decision.

A macOS banner (`stark run --notify`) is passive, so it still shows every update, except
under quiet, where it stays silent too.

## Wire contract

Snapshot gains `feed: {unread, urgent}` and `attention: {mode, effective, quiet_until}`,
and `features` lists `feed`. A surface that connects reads the items once with `feed`;
after that it follows the pushes.

| Command | Fence | Effect |
|---|---|---|
| `feed {include_read?}` | none (read) | counts, the newest 50 items oldest first, and the mode |
| `feed_ack {ids \| all: true, presence_gen}` | presence | mark updates read; repeating it changes nothing |
| `feed_announce {op_id, ids, presence_gen}` | presence | claim the right to interrupt; returns `announce`, the ids the caller may speak |
| `attention_set {op_id, mode \| quiet_for_s}` | lease only | set the standing mode, or a timed quiet |

Push: `feed`, the whole view, whenever it changes (an update lands, is read, is claimed,
or lapses; the mode changes; a timed quiet ends). It follows `presence` in the same pump,
so a surface learns it lost presence before it can see an offer made after that.

An item:

```json
{"id": 12, "kind": "ci_failure", "priority": "urgent", "repo": "o/r", "pr": 7,
 "summary": "test failure", "reason": "CI test concluded failure", "url": "https://...",
 "created": 1796660000.0, "read": false, "announced": false, "interrupt": true}
```

`interrupt` is the runtime's offer: the update may interrupt, is unread, is unclaimed, and
has not lapsed. It says nothing about who may take the offer; `feed_announce` decides.

`feed_announce` answers only the holder at its generation (`stale_presence` otherwise).
It claims nothing while a jack is open or the mode is quiet, and it returns exactly the
ids it claimed. A resend of the same `op_id` from the same surface returns the first
answer and claims nothing new, so a lost reply costs nothing. The claim commits before
the surface makes a sound: a surface that dies after claiming loses that one
interruption and never repeats it, and the update is still unread in the feed.

`attention_set` needs only the owner lease, like `loadout_set`: any authenticated
surface may quiet Stark, whoever holds presence. A resend of `op_id` changes nothing, so
a resent timed quiet never extends its deadline. Acknowledging and announcing act as
Stark's body and need presence, like `send`.

Operator CLI: `stark attention` shows the mode; `stark attention all|urgent|quiet` sets
it; `stark attention quiet --for 2h` sets a timed quiet. Changes go through the control
queue, so a running daemon applies them under its lease.

## What a surface must do

This is the whole client side rule set. StarkKit implements rules 2 to 4 (next section);
rules 1 and 5 need views the apps do not have yet.

1. Render `feed.unread` and `feed.urgent` wherever Stark is drawn. Any surface may show
   the list.
2. When a `feed` view arrives with items where `interrupt` is true, and this surface
   holds presence, is connected, is not muted, and sees no open handoff, send one
   `feed_announce` with those ids and a fresh `op_id`.
3. Speak or show exactly the ids in `announce`, as one utterance. For several, say the
   count and the most urgent. Compose the line from `repo`, `pr`, and `reason`; `summary`
   may carry text written by a third party and is for the eye.
4. Never interrupt for anything else: not on reconnect, not on relaunch, not for an item
   whose `announced` is true.
5. Offer `feed_ack` when the operator has seen the list, only while holding presence.

## StarkKit

The Swift half lives in `mac/StarkMac/Sources/StarkKit`, shared by both apps.

- `ClientState.feed` is the runtime's view (`FeedView`: counts, items, attention). The
  client asks for it once per connection and replaces it on every `feed` push. It is kept
  while disconnected and reset when the runtime's identity changes.
- `GatewayClient.setInterruptible(_:)` gates the claim. It starts false, so an app that
  never calls it never spends an update's one interruption. While it is true, and the
  surface is live, holds presence, sees no open jack, and the mode is not quiet, the
  client sends one `feed_announce` for the offered ids. A reply lost to a dropped
  connection is asked for again under the same `op_id`, so the runtime's first answer
  stands. A declined claim is not repeated until a new view or a presence change arrives.
- `ClientState.announcement` is the last claim this surface won. Nothing else is ever
  spoken, and it is never rebuilt from the feed.
- `NoticeMachine` fits the line around replies, beside `SpeechMachine`, which is
  unchanged. An announcement is spoken once, when it first appears, and only while the
  voice is armed and unmuted; otherwise it is dropped, not kept. It waits for a reply
  being read, and a reply that starts replaces it. Stop, mute, a new message, the
  microphone, leaving the screen, and losing presence end it. Nothing resumes.
- `FeedText.line` composes what is said from `repo`, `pr`, and `reason`. It never reads
  `summary`.
- `GatewayClient.ackFeed`, `setAttention`, and `quiet(for:)` send the remaining commands.
  A mode change refused as `fenced` or `draining` stays pending and goes out again under
  the same `op_id`.

To turn it on, an app forwards `SpeechCoordinator.canAnnounce` to
`GatewayClient.setInterruptible` after `voice.observe(_:)` and after every call that
changes mute, listening, or suspension (`StarkModel.apply` in StarkMac, `PocketModel` in
Stark Pocket). If the two disagree for a moment, the claim is made and the line is
dropped: silence, never a repeat.

## Code

| Module | Contents |
|---|---|
| `mac/StarkMac/Sources/StarkKit/Feed.swift` | `FeedItem`, `FeedView`, `AttentionState`, `Announcement`, `FeedText` |
| `mac/StarkMac/Sources/StarkKit/GatewayClient.swift` | feed state, the claim (`setInterruptible`, `claimOffers`), `ackFeed`, `setAttention`, `quiet(for:)` |
| `mac/StarkMac/Sources/StarkKit/Speech/NoticeMachine.swift` | when a claimed update is spoken; `SpeechCoordinator` runs it and reports `canAnnounce` |
| `prototype/gameshark/attention.py` | `priority_of`, `decide_in_txn`, `AttentionStore` (`set`, `view`, `ack`, `announce`) |
| `prototype/companion.py` | each new feed row records its decision in the insert's transaction; the banner hook hears it |
| `prototype/gameshark/store.py` | tables `attention`, `attention_ops`; additive columns on `notifications` |
| `prototype/gameshark/surface_api.py` | the four commands, the snapshot fields, the `feed` push |
| `prototype/stark.py` | `stark attention`; banners stay silent under quiet |

A database from before this phase migrates in place. Its existing updates have no
decision recorded and never interrupt; they still count by kind.

## Tests

- `tests/test_attention.py` (84): priority and modes, timed quiet, operation replay, the
  claim under every refusal (ghost, stale generation, open jack, quiet, lapsed, read,
  already claimed), crash after the claim commits, lease loss, restart, migration, and 40
  seeded random histories checked against N1 to N5 after every step.
- `tests/test_attention_gateway.py` (17): a scripted GitHub answer through the real
  monitor, journal, and gateway to a headless Mac and a paired phone; the same view on
  every surface; only the holder claims; quiet from a ghost surface; a jack between two
  updates; acknowledgement; schema checks; restart; the operator CLI.
- `mac/StarkMac/Tests/StarkKitTests/FeedTests.swift` (32): decoding a view copied from a
  real runtime; the spoken line never carrying `summary`; `NoticeMachine` alone and
  through `SpeechCoordinator` (once, after a reply, replaced by a reply, dropped when
  muted, ghost, or listening); the client against a fake runtime (no claim by default,
  one claim per offer, none as a ghost or under quiet, a lost answer, a declined claim,
  a stale claim, acknowledgement, a fenced mode change, a new identity).
- `IntegrationTests.aFailedCheckIsClaimedOnceStaysOutOfTheChatAndSurvivesRestart`: the
  Swift client against `stark run`, with the real monitor filing a failed check and an
  approval. One claim, nothing in the conversation, nothing offered again after a
  restart, then acknowledgement and a timed quiet. CI's `swift` job runs it.

## Known limitations

- **No delivery to a sleeping phone.** A surface hears the feed only while it is
  connected. iOS suspends Stark Pocket in the background, and waking it needs APNs,
  which would be the runtime's first outbound path to a third party. Not built.
- **Stark cannot discuss the feed.** Updates never enter the conversation, so asking him
  what is new gets no answer from this data. Putting them in a model's context would
  place text written by strangers (review comments) in front of the model; that needs
  its own design.
- **Priority is fixed per kind.** No per repository or per person rule, and no learning.
- **One lapse window for everything.** 15 minutes, whatever the kind.
- **At most once means sometimes never.** A surface that crashes between the claim and
  the sound loses that interruption. The update stays unread.
- **`stark ack` on the CLI is not fenced by presence**; it predates this phase and is
  unchanged.
- **The apps are not wired.** No badge, no list, no quiet control, and neither app calls
  `setInterruptible`, so nothing is spoken. Until they are, the only visible change is
  that banners stay silent under quiet.
- **The Swift half has run only in CI.** It was written without a local compiler and has
  never driven a real speaker.
