# Stark speaks up: the feed on every surface and an attention budget (Phase 4.5A)

Status: implemented and tested in CI on all three layers. The runtime decides; StarkKit
decodes, claims, and speaks; StarkMac and Stark Pocket are wired with a badge, a list,
Mark All Read, and a quiet control. CI also drives the real StarkMac through one update
against the real runtime. No person has accepted it: no one has heard the line or looked
at the views, and Stark Pocket has run only in a simulator's unit tests. The steps are
under Acceptance below.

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

This is the whole client side rule set. StarkKit implements rules 2 to 4 and the apps
implement rules 1 and 5 (next two sections).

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

To turn it on, an app sets `SpeechCoordinator.onCanAnnounce` to hand each value to
`GatewayClient.setInterruptible`. The coordinator calls it whenever `canAnnounce`
changes, whatever changed it: presence, mute, the microphone, or leaving the screen. If
the two disagree for a moment, the claim is made and the line is dropped: silence, never
a repeat.

## The apps

Both apps do the same four things and decide nothing.

- **The gate.** `StarkModel.init` and `PocketModel.init` set `voice.onCanAnnounce`.
  Stark Pocket also hands the current value to each new client, which starts unable.
- **The badge.** The unread count sits on Stark himself, red when something urgent
  waits, and beside a bell in the chat card's header (StarkMac) or the toolbar (Stark
  Pocket). A ghost surface shows it too.
- **The list.** The bell opens the unread updates, newest first: where each came from,
  when, the summary as plain text, and a link out when the update has an https page.
  Mark All Read is offered only where Stark is.
- **The mode.** Everything, Urgent only, Quiet, and Quiet for 1 or 8 hours. Choosing a
  mode ends a timed quiet. Any surface may set it.

Stop and a tap on Stark silence an update as they silence a reply
(`SpeechCoordinator.isSpeaking`). Hearing an update does not mark it read.

StarkMac's demo channel gained `starkctl updates open|close`, `starkctl ack`, and
`starkctl attention all|urgent|quiet|SECONDS`. Its `states.log` line gained
`feed=UNREAD/URGENT`, with `/speaking` while an update is read aloud, and `uview=`.

## Acceptance

Not done by a person. `mac/scripts/demo.sh --only updates --interactive` runs steps 1,
2, 3, 5, and 7 on the Mac alone, on a demo database with a scripted GitHub, and pauses
so you can confirm what you heard and saw. CI runs the same script without the pauses:
it proves StarkMac claimed the update, showed that it was saying it, and stayed silent
afterward, and it keeps the app's own snapshots (`update-spoken.png`,
`updates-list.png`) as the `starkmac-updates` artifact. Steps 4 and 6 need the iPhone.

On a Mac with the runtime, StarkMac, and a paired iPhone:

1. Watch a pull request and let a check fail. StarkMac says one line, such as
   `widget 42: CI test concluded failure.`, and the badge shows 1 in red on both devices.
2. Quit and relaunch StarkMac. He says nothing; the badge is still there.
3. Let an approval arrive. No sound under Urgent only; the badge counts 2.
4. Jack In on the iPhone, fail another check, and hear it on the phone only.
5. Choose Quiet for 1 Hour on either device and fail a check. No sound anywhere, and no
   banner; the list still grows.
6. End the quiet, mute the phone's voice, and fail a check. No sound on either device.
   Unmute within 15 minutes and the phone says it then; later, it never does.
7. Mark All Read where Stark is. Both badges clear. On the other device the button is
   disabled.

## Code

| Module | Contents |
|---|---|
| `mac/StarkMac/Sources/StarkKit/Feed.swift` | `FeedItem`, `FeedView`, `AttentionState`, `Announcement`, `FeedText` |
| `mac/StarkMac/Sources/StarkKit/GatewayClient.swift` | feed state, the claim (`setInterruptible`, `claimOffers`), `ackFeed`, `setAttention`, `quiet(for:)` |
| `mac/StarkMac/Sources/StarkKit/Speech/NoticeMachine.swift` | when a claimed update is spoken; `SpeechCoordinator` runs it and reports `canAnnounce` |
| `mac/StarkMac/Sources/StarkMac/FeedPanel.swift`, `StarkModel.swift`, `CompanionView.swift` | StarkMac's gate, badge, list, and mode menu |
| `ios/StarkPocket/Sources/PocketModel.swift`, `Views.swift` | Stark Pocket's gate (`PocketFeedClient`), badge, and Updates sheet |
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
- `mac/StarkMac/Tests/StarkKitTests/FeedTests.swift` (35): decoding a view copied from a
  real runtime; the spoken line never carrying `summary`; `NoticeMachine` alone and
  through `SpeechCoordinator` (once, after a reply, replaced by a reply, dropped when
  muted, ghost, or listening); the client against a fake runtime (no claim by default,
  one claim per offer, none as a ghost or under quiet, a lost answer, a declined claim,
  a stale claim, acknowledgement, a fenced mode change, a new identity).
- `IntegrationTests.aFailedCheckIsClaimedOnceStaysOutOfTheChatAndSurvivesRestart`: the
  Swift client against `stark run`, with the real monitor filing a failed check and an
  approval. One claim, nothing in the conversation, nothing offered again after a
  restart, then acknowledgement and a timed quiet. CI's `swift` job runs it.
- `ios/StarkPocket/Tests/StarkPocketTests.swift`, `PocketFeedTests` (4): the gate reaches
  the client on presence, mute, and leaving the screen; a claimed update is spoken once
  and is not a row; marking read needs Stark here and the mode does not; an older
  runtime shows no feed.
- `prototype/tools/acceptance.py`, step 10 (`mac/scripts/demo.sh --only updates`, in
  CI's `swift` job, about 30 s): the built `StarkMac.app` against `stark run`. A failed
  check is claimed by `mac` and shown as being said once; after a relaunch, for an
  approval, and for a failure under a timed quiet the app stays silent; the list opens;
  Mark All Read clears both counts; no row enters the conversation.
- The views have no assertions on what they draw. The acceptance run saves snapshots; no
  test reads them.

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
- **No person has accepted it.** The Swift code was written without a local compiler.
  CI built it, ran its tests, and drove the real StarkMac through one update, but no one
  has heard the line through a speaker or looked at the badge, the list, or the menu.
  Stark Pocket's views have never been on a screen.
- **A banner and a spoken line can coincide.** `stark run --notify` still posts a macOS
  banner for an update StarkMac also says aloud.
- **The list shows unread updates only**, at most the newest 50, and marks all of them
  read at once. There is no per update dismissal in the apps.
