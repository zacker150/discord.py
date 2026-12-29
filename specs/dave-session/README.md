# How the voice client follows DAVE

DAVE is Discord's end-to-end encryption for calls. This folder has a TLA+ model of how the library follows it, scripts
that show each bug on the real library, and a patch with the proposed fixes. **The library itself is not changed.**

TLA+ describes a system as states and steps. Its checker, TLC, tries every order of steps and reports any order that
breaks a rule.

## The most important result

**With davey 0.2.0 or later, the bot joins an encrypted call but never sends any audio.** `pyproject.toml` allows
`davey>=0.1.0`, so a fresh install gets 0.2.2 and has this bug. davey is the package that does the encryption.

Measured with `repro/davey_versions.py`. "Heard" means that another real davey session decrypted what the bot sent.

| davey | Current library, encrypted call | With `proposed.patch` | Bob joins, before the server executes that change |
|---|---|---|---|
| 0.1.6 | heard | heard | unreadable to members who haven't processed the change yet |
| 0.1.7 | heard | heard | the same |
| 0.2.0 | **silence** | heard | heard |
| 0.2.2 | **silence** | heard | heard |

- Before 0.2.0, `process_commit` and `process_welcome` installed the new keys at once.
- Since 0.2.0 they don't. The library has to call `prepare_transition` and `execute_transition` (davey changelog,
  0.2.0, "Breaking"). It calls neither. 0.2.2 behaves like 0.2.0 here.
- The last column is a gap in davey 0.1.x itself: the bot switches keys before the server says so. No change to this
  library can fix it there.
- The test suite passes on 0.2.2 all the same, because it uses stand-ins for davey.

**One fix can support both versions**, and the patch does: it makes the two calls only if davey has them.

**Recommendation:**
1. Now: limit the range to `davey>=0.1.0,<0.2`. That one line stops fresh installs from being silent.
2. With the fix: require `davey>=0.2.2,<0.3` and drop the version checks from the patch. 0.2.x switches keys at the right
   moment, and its changelog says 0.2.2 fixes malformed messages that could crash the process. The upper limit is there
   because a minor release broke this library before. Release the fix and the new range together: with 0.2.x and
   without the fix, the bot is silent.

## Words used here

- **Version**: 1 means the call is encrypted with DAVE, 0 means it isn't. Transport encryption to Discord is always on.
- **Group**: the people who share the call's keys. A **commit** changes it. A **welcome** lets a new member in.
- **Key package**: what a client sends to be let in. Only its newest one works.
- **Transition**: a change the server announces with a number and later **executes**. Number 0 takes effect at once.
- **Passthrough**: accepting unencrypted audio from others, for use around a downgrade.
- **External sender**: the server's public key, needed to check group messages (opcode 25).

## What is modeled

`DaveSession.tla` has:
- the event loop, which handles one frame at a time and can be interrupted or cancelled at every network send;
- the audio player's thread, which checks that the bot is connected and later encrypts a frame;
- a receive extension that holds `dave_lock` for a while;
- the parts of davey that matter, for both version lines (`OldDavey`);
- the connection, only as: lost, reset, opened, connected. Its own model is elsewhere;
- a server that follows the protocol text, with frames in flight in both directions.

Optional events, in any order and mix: the connection drops, the bot is moved (either of Discord's two events first), a
send fails, a welcome, commit or proposal is unusable, someone joins or leaves, a downgrade, an upgrade, and everybody
else leaving.

A step in the model is a stretch of Python without a network wait and without letting go of `dave_lock`. All code that
changes DAVE state holds that lock, so other threads see such a stretch as one step.

## Properties

| Name | In plain words |
|---|---|
| `NoPlaintext` | No audio leaves without DAVE while the version the server last told us is 1. |
| `ReadyIsTrue` | The client reports ready only for a transition it prepared. |
| `ExecutedCallbackIsTrue` | `on_dave_transition_executed` reports only transitions that were executed. |
| `PlayerKeepsPlaying` | The player never asks davey to encrypt without a key, which would end playback. |
| `CapNotHit` | The model's limit on how often the server adds the client is never reached. A check of the model, not the code. |
| `TypeOK` | Every variable has a sensible value. |
| `Converges` | When the server stops changing the call, the client ends up with its version, group and key. |
| `Recovers` | After a refused commit or welcome, the client joins again or the call stops using DAVE. |
| `PassthroughCloses` | An encrypted call stops accepting unencrypted audio. |
| `HandlerFinishes`, `PlayerFinishes` | Neither the event loop nor the player waits forever. |

The last five say that something happens eventually. They assume that threads keep running, that frames on an open
connection arrive, that the server answers key packages and executes its transitions, and that the receive extension
always lets go of the lock. The `AssumptionUnlock` configs show that the last one is needed. Nothing is assumed about
the optional events.

## Bugs

All were reproduced on the unmodified library with real davey. Only the server is fake. All fixes are in
`proposed.patch`, and the same scripts no longer find the bugs with it.

| Name, severity | What goes wrong | Trigger | Where | Breaks | davey 0.1.6 / 0.2.2 |
|---|---|---|---|---|---|
| `NoDaveyTransitions`, critical | The bot is in the call but silent. | Any encrypted call. | `gateway.py:1075-1106`, `1186-1231`; `voice_state.py:289`, `354` | `Converges` | no / **yes** |
| `KeyPackageChase`, high | The bot never gets back into the group. It replaces its key package because of proposals that aren't for it, so the welcome already on its way is useless, and so on. | One unusable welcome while someone else joins. See below. | `gateway.py:1176` | `Converges` | **yes** / **yes** |
| `LostSender`, high | Every welcome is refused, for good. | Opcode 25 arrives before the call is encrypted. Discord documents that it may be sent "immediately on voice gateway connection". | `gateway.py:1139` | `Converges` | **yes** / **yes** |
| `StaleChannel`, high | `bot.channel` stays the old channel. With davey 0.2.x every welcome is then refused. | A move whose server event comes before its state event. The library's docs call the order unspecified. | `voice_state.py:404` | `Converges` | only `bot.channel` / **yes** |
| `PlaintextAfterReset`, medium (privacy) | One frame goes to the old server without DAVE. It still has transport encryption. | A move while playing. It happened by itself in 9 and 18 of 400 moves (`plaintext_rate.py`), and in 0 with the fix. | `voice_client.py:491`, `voice_state.py:854` | `NoPlaintext` | **yes** / **yes** |
| `LateDowngrade`, medium | The bot sends plaintext in an encrypted call, and can't recover from a bad welcome. | The server executes a downgrade after announcing the next upgrade. See below. | `gateway.py:1113`, `1206`, `1229` | `NoPlaintext`, `Recovers` | **yes** / **yes** |
| `StuckPassthrough`, medium | An encrypted call keeps accepting unencrypted audio. | After a downgrade: a welcome with transition 0, or a downgrade that is never executed. See below. | `voice_state.py:367`, `gateway.py:1204`, `1227` | `PassthroughCloses` | no / **yes** |
| `IgnoredCommitAcked`, low; high with davey 0.1.x | 0.2.x: the client reports ready for a commit davey ignored. 0.1.x: davey raises instead, so the client replaces its key package, which also starts the chase above. | A commit on its way while the client waits to be let in. | `gateway.py:1195` | `ReadyIsTrue`; `Converges` on 0.1.x | other effect / **yes** |
| `PhantomExecuted`, low | `on_dave_transition_executed` is called for a transition that was refused or unknown. Its docs say it is called after a transition "has been executed". | The server executes a transition the bot refused. | `gateway.py:1103` | `ExecutedCallbackIsTrue` | **yes** / **yes** |

**The protocol text neither describes nor rules out an overlap of a downgrade and an upgrade.** `LateDowngrade` needs
one. So does the "never executed" half of `StuckPassthrough`; the transition 0 half does not. It is not known whether
Discord's server ever does this.

`StuckPassthrough` shows on 0.2.x only once `NoDaveyTransitions` is fixed, because before that davey has nothing to
decrypt with. Its script makes the missing `prepare_transition` call itself.

### Smallest fixes

| Bug | Fix |
|---|---|
| `NoDaveyTransitions` | Call `prepare_transition` for opcode 21 and after each commit or welcome, and `execute_transition` for opcode 22. `can_encrypt` must ask `session.can_encrypt`, not `session.ready`. |
| `KeyPackageChase` | While the client isn't in the group, ignore proposals it can't use. In the group, invalid proposals still re-key. |
| `LostSender` | Remember the external sender, give it to a new session, forget it on reset. |
| `StaleChannel` | Call `_update_voice_channel` in the `got_voice_server_update` branch too. |
| `PlaintextAfterReset` | In `_get_voice_packet`, under the lock, drop the frame if not connected. The state always changes before the reset, so the lock makes this safe. |
| `LateDowngrade` | Forget pending transitions when opcode 24 announces a new group. |
| `StuckPassthrough` | Close passthrough whenever version 1 takes effect, also for transition 0. Closing never extends it, in either davey line. |
| `IgnoredCommitAcked` | Ignore a commit while `session.status` is inactive or pending. |
| `PhantomExecuted` | `_execute_transition` returns whether it executed. |

`DesignReadyFlag.cfg` shows why the second half of the first fix matters. When everybody else leaves, davey 0.2.x has
no key but `ready` is still true. Encrypting then raises an exception in the player, which ends playback.

The patch makes 18 existing tests fail, only because their hand-built stand-ins lack attributes: `_state`,
`dave_external_sender`, `status` and `SessionStatus`. With those added, all 99 tests in the three DAVE test files pass.

### Can the client and server keep missing each other forever?

Yes. `repro/key_package_chase.py` ran for 6 seconds after one unusable welcome. The bot was refused dozens of times and
never got in. It depends on what the server does with a key package that arrives while an earlier one is being
committed. The text allows both: it may "revoke in-flight proposals", or "finalize committing a previous in-flight add
proposal for the same user".

| | Server finishes the earlier one | Server revokes it |
|---|---|---|
| davey 0.2.2 | never joins if a commit takes 0.5 or 1 times the one-way delay; joins at 3 times | joins |
| davey 0.1.6 | never joins at 0.5, 1 or 3 times | never joins at 1 time; joins at 0.5 and 3 |

How often this happens on Discord is unknown. Re-keying on invalid proposals was a deliberate choice (6bc9d69c), and the
fix keeps it for a client that is in the group. The protocol text names three reasons for a new key package, and
rejected proposals aren't one of them.

## Configs

`DaveSession.cfg` and the two old-davey and deep ones must report no error. All others must fail as shown.

| Config | What it checks | Result | States | Time |
|---|---|---|---|---|
| `DaveSession.cfg` | everything fixed, davey 0.2, two events | no error | 193,551 | 7 min 16 s, with coverage |
| `DaveSessionOldDavey.cfg` | the same, davey 0.1 | no error | 99,629 | 2 min 15 s |
| `DaveSessionDeep.cfg` | everything fixed, davey 0.2, three events | no error | 1,623,063 | 28 min 19 s |
| `DaveSessionDeepOldDavey.cfg` | the same, davey 0.1 | no error | 765,517 | 12 min 49 s |
| `AsWritten.cfg` | nothing fixed, davey 0.2 | breaks `NoPlaintext` | 2,622 | 3 s |
| `AsWrittenOldDavey.cfg` | nothing fixed, davey 0.1 | breaks `NoPlaintext` | 2,600 | 3 s |
| `NoDaveyTransitions.cfg` | all but this fix | breaks `Converges` | 291 | 2 s |
| `KeyPackageChase.cfg` | all but this fix | breaks `Converges` | 238,205 | 33 s |
| `LostSender.cfg` | all but this fix | breaks `Converges` | 33,679 | 8 s |
| `StaleChannel.cfg` | all but this fix | breaks `Converges` | 24,219 | 6 s |
| `PlaintextAfterReset.cfg` | all but this fix | breaks `NoPlaintext` | 373 | 2 s |
| `LateDowngrade.cfg` | all but this fix | breaks `NoPlaintext` | 4,367 | 2 s |
| `LateDowngradeRecovery.cfg` | all but the `LateDowngrade` fix | breaks `Recovers` | 57,033 | 10 s |
| `StuckPassthrough.cfg` | all but this fix | breaks `PassthroughCloses` | 5,993 | 3 s |
| `IgnoredCommitAcked.cfg` | all but this fix | breaks `ReadyIsTrue` | 1,885 | 2 s |
| `IgnoredCommitOldDavey.cfg` | all but the `IgnoredCommitAcked` fix, davey 0.1 | breaks `Converges` | 901,389 | 1 min 56 s |
| `PhantomExecuted.cfg` | all but this fix | breaks `ExecutedCallbackIsTrue` | 485 | 2 s |
| `DesignReadyFlag.cfg` | everything fixed, but `can_encrypt` asks `ready` | breaks `PlayerKeepsPlaying` | 228 | 2 s |
| `AssumptionCrossing.cfg` | everything fixed, server uses a key package that crossed its opcode 24 | breaks `Converges` | 788,015 | 4 min 51 s |
| `AssumptionUnlock.cfg` | everything fixed, the lock may be kept forever | breaks `HandlerFinishes` | 861 | 2 s |
| `AssumptionUnlockPlayer.cfg` | the same | breaks `PlayerFinishes` | 291 | 2 s |

States are distinct states, with two workers. A failing run stops at the first error, so its count can differ a little.

Why the limits are large enough:
- **Optional events (`MaxEvents`)**: no bug here needs more than three. Every mix of three is checked for all rules
  except `HandlerFinishes` and `PlayerFinishes`, which are checked for every mix of two. A bug that needs four events
  would be missed.
- **Tries to add the client (`MaxAdds` = 8)**: with everything fixed, the limit is never reached (`CapNotHit`), so it
  hides nothing. Without the `KeyPackageChase` fix it is reached.
- **Frames on their way to the client (3)**: with 5, no error either: 3,209,502 states for the safety rules with three
  events, and 290,296 states for all rules with two events (davey 0.2).
- **Members**: "somebody else" is one party. Who exactly joins or leaves makes no difference to the client's steps.

With `-coverage 1`, `DaveSession.cfg` takes every action of the model. Each property fails in at least one config above,
except `CapNotHit`, covered in the list, and `TypeOK`.

## Commands

From this folder. `tla2tools.jar` is TLC, from the TLA+ project:

    java -cp tla2tools.jar tlc2.TLC -config DaveSession.cfg DaveSession.tla

Add `-coverage 1` to count how often each action was taken.

From `repro/`, with the library's `voice` extra installed. `REPRODUCED` and exit code 0 mean that the bug is there:

    python never_encrypts.py
    python key_package_chase.py 1 finish
    python lost_sender.py
    python stale_channel.py
    python plaintext_after_reset.py
    python late_downgrade.py
    python stuck_passthrough.py
    python ignored_commit.py IgnoredCommitAcked
    python ignored_commit.py PhantomExecuted
    python davey_versions.py
    python plaintext_rate.py

To try the fixes, apply `proposed.patch` to a copy of the repository and set `DISCORD_PATH` to that copy.

## Assumptions TLC doesn't check

- The server sends proposals only to clients it counts as members, or to everyone before the first group exists.
- The server adds a client again when it sends a new key package.
- After opcode 24, the server doesn't use a key package sent before the client saw that opcode. The text doesn't promise
  this. `AssumptionCrossing.cfg` shows that without it the chase can still start, after an unusable welcome, a downgrade
  and an upgrade within one round trip. The client then does only what the text tells it to do, so no fix is proposed.
- A failed send means that the websocket is closing. That is when aiohttp raises.
- When a move's state event is late, the server tries to add the client at most twice before it arrives.
- "Sent" means the moment the player decides under the lock. A frame built just before a change can still leave after it.

## Looked like bugs, but aren't

- **Audio stops from opcode 24 until the new group is ready.** Intended: `send_audio_packet` documents it, and tests
  check it. The bot stays silent instead of sending plaintext.
- **Rejected proposals re-key without opcode 31.** Intended and tested. Only doing it outside the group is a bug.
- **A lost connection in the middle of a handler.** The handler is cancelled or its send fails, and the reset that
  follows clears everything.
- **A failed "ready" frame leaves the transition pending.** Intended and tested: the server may have received it.
- **An upgrade through opcode 21 with an old session sends no key package.** The protocol uses opcode 24 for upgrades.
- **With two commits in flight, executing the first already uses the second's key.** davey does this by itself.

## Left out

- The voice connection's own steps, resuming, and a disconnect for good.
- Protocol versions above 1. davey supports only version 1.
- An upgrade through opcode 21.
- Video, decryption, and the timing of davey's ten-second limits.
- A receive extension that breaks the lock's documented rules.
