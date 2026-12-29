# The voice client API

A bot joins a voice channel with `channel.connect()`. That returns a `VoiceClient`, which has `move_to()` and
`disconnect()`. This folder checks what happens when a program uses those calls in unlucky ways: several tasks at once,
a call that is cancelled halfway, a move during a join, or `Client.close()` in the middle of anything.

Behind a `VoiceClient` is a `VoiceConnectionState` (`discord/voice_state.py`). It works like this:

- To join, move or leave, the library sends one message over the bot's main connection to Discord, the *gateway*.
- Discord answers a join or a move to another channel with two events. The *state* event says which channel the bot is
  in. The *server* event says which voice server to use, with a new token. It answers a leave with a state event without
  a channel. When a moderator moves or kicks the bot, the same events come, and nothing in them says who did it.
- With both events, a task called the *connector* opens a websocket to the voice server and does a handshake. Then a
  second task, the *runner*, watches that websocket and reconnects when it closes.
- The library allows one voice client per guild. The one it has is the *registered* client, and gets the events.

This folder has a TLA+ model of that, scripts that show 20 bugs in the real code, and a patch that fixes them. **The
library itself is not changed.** TLA+ is a language for describing a system as steps. The program TLC then tries every
order in which the steps can happen.

## Bugs

All were reproduced on the unmodified library with a fake Discord (`repro/repro.py`). All fixes are in
`proposed.patch`. Line numbers are those of 6a4a72e4, in `discord/voice_state.py` unless another file is named.

| Name | What goes wrong | Where | Trigger | Property broken | Config | Severity |
|---|---|---|---|---|---|---|
| `cancel` | The client stays registered and the bot stays in the channel, though `connect()` raised. From then on, `connect()` says "Already connected to a voice channel." | 500-511, `abc.py:2151` | `connect()` is cancelled, for example by `asyncio.wait_for` around it | `NothingLeft` | `No_cancel` | high |
| `gone` | `move_to()` waits for a client that no longer exists, forever if it has no timeout. Called on such a client, it brings the bot back into voice with no client. | 651-668 | the bot is kicked, or somebody disconnects it, before or during `move_to()` | `CallsEnd`, `StaysEnded` | `No_gone`, `No_gone_Zombie` | high |
| `joining` | `disconnect()` doesn't stop a first join. The bot joins again up to 7 s later. | 573 | `disconnect(force=True)` while `connect()` still runs | `StaysEnded` | `No_joining` | high |
| `force` | `disconnect()` without `force=True` unregisters the client and does nothing else: the bot stays in voice, and the client keeps running. | 569, `voice_client.py:462` | `disconnect()` while the client connects or reconnects | `FullDisconnect`, `Vanishes` | `No_force`, `No_force_Vanishes` | high |
| `evict` | An old client unregisters its replacement and takes it out of voice. | `voice_client.py:192`, 724 | `disconnect()` twice, or on an old client, while a new one exists | `NoEviction` | `No_evict` | medium |
| `stale` | A new client takes the answer to an earlier client's leave for a kick, and gives up. So the join after a failed one fails too. | 379-388 | `connect()` right after one that timed out or was rejected | `NoStaleKick` | `No_stale` | medium |
| `restart` | `connect()` raises `CancelledError`, though nobody cancelled it, and its client goes on. | 487, 501, 631 | the bot is moved while it joins | `NoFalseCancel` | `No_restart` | medium |
| `shutdown` | `Client.close()` waits up to 30 s for each voice client, for an event that nobody reads. | 610-616 | Ctrl+C while the bot is in voice | `QuickExit` | `No_shutdown` | medium |
| `rejoin` | A bot that is moved while it joins sends another join. If a second move is on its way, that join undoes it, which looks like yet another move. The bot then jumps between the two channels without end: 33 extra joins in a second, with 20 ms between bot and Discord. | 418, 474, 527 | two quick moves while the bot joins | `KeepsMoves`, `Settles` | `No_rejoin`, `No_rejoin_Endless` | medium |
| `silent` | `move_to()` returns as if it had worked when it times out. Its documentation says it raises. | 669-673 | Discord ignores the move, for example because the channel is full | `HonestMove` | `No_silent` | medium |
| `movestate` | A healthy client says it isn't connected, or never follows a move. `move_to()` overwrites the state that says it's connected. | 861-863 | `move_to()` is cancelled or ignored, or Discord leaves the old websocket open after a move | `Settles` | `No_movestate` | medium |
| `handler` | An event handler that was closing a websocket restarts the connection afterwards, though the client was disconnected or has already followed a second move. | 417-425, 473-482 | `disconnect()`, or a second move, in the moment after a move during a join | `StaysEnded` | `No_handler` | low |
| `arrive` | `move_to()` returns while the bot is still in the old channel. | 668 | two `move_to()` calls at once, or a move while reconnecting | `HonestMove` | `No_arrive` | low |
| `pending` | `move_to()` back to the current channel does nothing while a move away from it is under way. The bot ends up in the other channel. | 657 | two `move_to()` calls at once | `HonestMove` | `No_pending` | low |
| `swallow` | A cancelled `disconnect()` returns normally, so the task that was cancelled goes on. | 619 | `disconnect()` is cancelled while it waits for Discord's answer | `CancelArrives` | `No_swallow` | low |
| `oldpython` | On Python 3.10, `asyncio.TimeoutError` isn't `TimeoutError`, so `disconnect()` raises it and leaves the client registered. | 617 | Python 3.10, and Discord doesn't confirm a leave in time | `NothingLeft` | `No_oldpython` | low |
| `clock` | Every change of state starts `move_to()`'s timeout again, so it can wait far longer than asked. | 709 | the client fails to reconnect again and again during a move | `CallsEnd` | `No_clock` | low |
| `channel` | The client overlooks a move, and believes it's still in the channel before it. When it joins again, it takes the bot back there. | 404-405 | two quick moves, or one while the bot joins | `Settles` | `No_channel` | low |
| `late` | The client says for good that it isn't connected, though it is. The state is written after a wait, over a newer one. | 463-464 | two moves while the old websocket closes slowly | `Settles` | `No_late` | low |
| `early` | The client misreads Discord's answer, because it writes down what it asked for only after the send has returned. The join then times out. | 527-530, 724-726 | the answer comes before the send returns, which needs a full network buffer | `NoMissedAnswer` | `No_early` | low |

`oldpython` was reproduced on Python 3.10.8 and can't happen on newer versions. All others were reproduced on 3.14.6.
`clock` was reproduced by changing the state by hand, `early`, `late` and `handler` by holding up a send or a close, and
`restart`, `channel`, `rejoin` and part of `joining` and `stale` by holding up a handshake or its websocket. The rest need
no more than an ordinary delay.

## Fixes

The patch rests on six rules. Each covers several bugs.

1. **A client is closed once, and stays closed.** `disconnect()` marks the client before it waits for anything, and stops
   the connector as well as the runner. Afterwards nothing may join again. An event handler that was closing a websocket
   goes on only if nobody has closed or restarted the client meanwhile. A second `disconnect()` only waits for the first.
   (`joining`, `handler`, `force`, `gone`, part of `evict`)
2. **What the client asked for is written down before the send, and what it was told is written down at once.** `move_to()`
   leaves the state alone and follows its own move as it follows a moderator's. While no join is out, `move_to()` only
   changes the channel that the next join asks for. (`early`, `late`, `channel`, `movestate`)
   **It joins only if it isn't in voice.** A client that was moved while joining starts over with the events Discord sends
   for the move, and asks for nothing. (`rejoin`)
3. **A client only acts for its own place.** It unregisters only itself, sends no leave when another client has replaced
   it, and ignores a leave that arrives before Discord has confirmed its join. (`evict`, `stale`)
4. **`connect()` waits for the client, not for one task.** A move may replace the connector. If the caller is cancelled,
   `connect()` disconnects, then raises. (`cancel`, `restart`)
5. **One way to wait, with one timer.** It passes cancellations on. It never waits for events once the bot is shutting
   down. (`clock`, `swallow`, `oldpython`, `silent`, `arrive`, `pending`, `shutdown`)
6. **`asyncio.timeout` instead of `asyncio.wait_for`**, or `async_timeout` on Python 3.10, which the library already
   needs there. Before Python 3.12, `wait_for` can lose a cancellation, and it runs the join in a task of its own, which
   sent a join after the leave.

The patch changes one existing test, `test_a_move_while_joining_starts_over`. That test expected the `CancelledError` of
`restart`. It still checks what it was written for: a move during a join starts over, ends up in the new channel, and
has an open socket.

### What users would notice

- `move_to()` raises `asyncio.TimeoutError` when the move doesn't happen in time, as its documentation says, and
  `ClientException` when the client is or gets disconnected. Today it returns normally.
- During a move, the client stays connected until Discord has moved it: `is_connected()` stays true and audio goes on.
- `disconnect()` without `force=True` also stops a client that is connecting or reconnecting. `force` has no effect
  any more.
- A second `disconnect()` waits for the first one to finish, and sends nothing.
- A cancelled `disconnect()` cleans up at once and raises `CancelledError`.
- A cancelled `connect()` disconnects the bot. If Discord had already answered the join, this first waits for the answer
  to the leave.
- A move during `connect()` no longer raises `CancelledError`. `connect()` returns, connected to the new channel.
- An ended client can't be used again. Calling its `connect()` raises `ClientException`.
- `disconnect()` and `cleanup()` of an old client leave its replacement alone.
- `Client.close()` still tells Discord that the bot leaves, but doesn't wait for the answer.

A subclass of `VoiceClient` sees its methods called with the same arguments and in the same order as today
(`test_a_subclass_sees_the_same_calls_as_today`). Other `VoiceProtocol`s only get the changed `cleanup()`.

### Known limits

- **Events don't say who caused a leave.** If a kick passes a request on its way, a client can take the kick for the
  answer to its own leave, and then that answer for a kick. It gives up, as after a kick. `NoStaleKick` and
  `NoMissedAnswer` leave out runs in which a request and an event passed each other.
- **Connecting again at once can fail.** If `disconnect()` comes while Discord hasn't answered a reconnect, or `connect()`
  is cancelled before Discord has answered it, the next client may get those answers. That attempt can fail or take
  longer. The one after it works (`test_known_limit`).
- **A leave that is never sent leaves the bot shown in voice**, as today: when the gateway is down, or when the task is
  cancelled while the library's rate limiter holds the message back.
- `disconnect()` on a client that isn't in voice can still wait for its whole timeout, 30 s by default, as today.
- **The state event has to come before the server event**, as the library assumes already. Discord's documentation
  doesn't promise it. If the server event came first, joins and moves would still work, but a move *during* a join would
  time out: `connect()` raises, or a reconnecting client tries again. Today the client undoes such a move instead, and
  stays connected in the old channel.
- Other `VoiceProtocol`s that are cancelled in `connect()` stay registered, as today.
- Before Python 3.12, `DiscordVoiceWebSocket.poll_event` in `gateway.py` can still lose a cancellation, because it uses
  `asyncio.wait_for`.
- `SocketReader`, the thread that reads voice packets, never ends if it's stopped while it still starts. That is
  `StartupReset` in the socket reader's model (branch `tla/socket-reader`), whose patch fixes it.

## Together with the other patches

| Patch | Overlap | Together |
|---|---|---|
| DAVE, `tla/dave-session` (cd6cbba0) | One hunk conflicts: its `StaleChannel` fix adds a line to `voice_state_update` (its `@@ -403,6 +431,7 @@`). This patch rewrites that method and always updates the channel, so leave that hunk out. | Without that hunk, both apply cleanly in any order. |
| Socket reader, `tla/socket-reader` (29ad28aa) | none: it changes the `SocketReader` class, and this one what comes after it | Both apply cleanly in any order. |
| Audio player, `tla/audio-player` | It has no patch yet. This one changes `VoiceClient.disconnect`'s docstring, and only indents the call of `voice_client.stop()` in `disconnect()`. | not checked |

With this patch, the DAVE patch without that hunk, and the socket reader patch, in three different orders:

- the result is the same;
- the same 18 existing tests fail as with the DAVE patch alone, whose README explains them;
- every script in `repro/` here passes;
- the scripts of the other two folders find none of their bugs. `stale_channel.py` needs a change first: it closes the
  newest websocket, which used to be the old server's. With this patch it's the new one, so close `connections[0]`.
  `davey_versions.py` and `plaintext_rate.py`, which only measure, were not run. `high_descriptor` doesn't run on Windows.

## Properties

| Property | In plain words |
|---|---|
| `NoEviction` | An ended client never unregisters its replacement or takes it out of voice. |
| `StaysEnded` | After `disconnect()`, a client never joins or moves again. |
| `FullDisconnect` | `disconnect()` disconnects, whatever the client is doing. |
| `NoStaleKick` | A client only gives up because of a kick if there was one. |
| `NothingLeft` | When `connect()` or `disconnect()` has returned or raised, no client is left that nobody will clean up. |
| `NoFalseCancel` | `connect()` raises `CancelledError` only if its task was cancelled. |
| `CancelArrives` | A cancelled task gets its `CancelledError`. |
| `HonestMove` | `move_to()` returns only if the client is connected to that channel, and raises otherwise. |
| `KeepsMoves` | The library never moves the bot back to where it was before a move. |
| `NoMissedAnswer` | A join that Discord has answered doesn't time out. |
| `QuickExit` | `Client.close()` never waits out a timeout. |
| `CallsEnd` | Every call ends at some point. The exception is a `move_to()` without a timeout while its client lives. |
| `Settles` | In the end, the registered client is connected to the channel Discord has the bot in, or there is none. |
| `Vanishes` | In the end, a client that isn't registered is out of voice, with no task and no websocket. |

The last three are about what must happen at some point, the others about what may never happen. `TypeOK` only checks the
model itself. Every other property fails in at least one config below.

## Configs

| Config | What is fixed | Expected result | Different states | Time |
|---|---|---|---|---|
| `VoiceClientApi` | all fixed: 2 calls, 1 fault | passes | 76,868 | 4 min 57 s |
| `ThreeCalls` | all fixed: 3 calls, no faults | passes | 60,092 | 3 min 21 s |
| `TwoFaults` | all fixed: 1 call, 2 faults | passes | 5,004 | 6 s |
| `NoReconnect` | all fixed: `connect(reconnect=False)`, 2 calls, 1 fault | passes | 35,572 | 1 min 34 s |
| `NeverConnects` | all fixed: 2 calls, and errors that never stop. `Settles` is left out, since no client can connect then. | passes | 11,332 | 15 s |
| `Safety22` | all fixed: 2 calls, 2 faults, without the last three properties | passes | 559,088 | 31 s |
| `Safety31` | all fixed: 3 calls, 1 fault, without the last three | passes | 1,665,016 | 46 s |
| `Safety40` | all fixed: 4 calls, no faults, without the last three | passes | 808,006 | 22 s |
| `ThreeClients` | all fixed: 3 clients, 3 calls, 1 fault, without the last three | passes | 2,997,266 | 1 min 38 s |
| `AsWritten` | nothing fixed: 2 calls, 1 fault | `NothingLeft` fails | 21 | 1 s |
| `No_arrive` | all but `arrive` | `HonestMove` fails | 6,431 | 2 s |
| `No_cancel` | all but `cancel` | `NothingLeft` fails | 21 | 1 s |
| `No_channel` | all but `channel` | `Settles` fails | 2,301 | 2 s |
| `No_clock` | all but `clock` | `CallsEnd` fails | 10,385 | 8 s |
| `No_early` | all but `early` | `NoMissedAnswer` fails | 1,152 | 2 s |
| `No_evict` | all but `evict` | `NoEviction` fails | 191 | 1 s |
| `No_force` | all but `force` | `FullDisconnect` fails | 23 | 1 s |
| `No_force_Vanishes` | all but `force` | `Vanishes` fails | 23,962 | 5 s |
| `No_gone` | all but `gone` | `CallsEnd` fails | 14,318 | 4 s |
| `No_gone_Zombie` | all but `gone` | `StaysEnded` fails | 133 | 1 s |
| `No_handler` | all but `handler` | `StaysEnded` fails | 884 | 1 s |
| `No_joining` | all but `joining` | `StaysEnded` fails | 33 | 1 s |
| `No_late` | all but `late` | `Settles` fails | 2,605 | 2 s |
| `No_movestate` | all but `movestate` | `Settles` fails | 25,461 | 5 s |
| `No_oldpython` | all but `oldpython` | `NothingLeft` fails | 120 | 1 s |
| `No_pending` | all but `pending` | `HonestMove` fails | 2,387 | 2 s |
| `No_rejoin` | all but `rejoin` | `KeepsMoves` fails | 176 | 1 s |
| `No_rejoin_Endless` | all but `rejoin` | `Settles` fails | 2,993 | 2 s |
| `No_restart` | all but `restart` | `NoFalseCancel` fails | 1,592 | 2 s |
| `No_shutdown` | all but `shutdown` | `QuickExit` fails | 200 | 1 s |
| `No_silent` | all but `silent` | `HonestMove` fails | 133 | 1 s |
| `No_stale` | all but `stale` | `NoStaleKick` fails | 10,703 | 2 s |
| `No_swallow` | all but `swallow` | `CancelArrives` fails | 198 | 1 s |

All gave the expected result, on a shared PC with 2 workers. Where a safety property fails, TLC stops early, and the
number of states varies a little between runs. Every bug's config leaves out that one fix only.

`Safety22` takes every step of the model at least once. In `AsWritten` without properties, three steps never happen: two exist
only with the fixes, and one needs two faults.

## Commands

From this folder, with `tla2tools.jar`:

    java -cp tla2tools.jar tlc2.TLC -lncheck final -config VoiceClientApi.cfg VoiceClientApi.tla

Add `-coverage 1` to count how often each step was taken. `-lncheck final` checks the last three properties once, at the
end.

The scripts need the library's `voice` and `test` extras. Run them from the root of a copy of the repository:

    python -m pytest -q <this folder>/repro/repro.py -p no:cacheprovider       # the bugs: fails without the patch
    python -m pytest -q <this folder>/repro/check_fix.py -p no:cacheprovider   # tries to break the patch

To try the fix, run `git apply <this folder>/proposed.patch` in the copy first.

- **Without the patch**, 31 of the 33 tests in `repro.py` fail on Python 3.14. The others are `test_the_fake_works`, which checks
  the fake Discord, and `test_oldpython`, which fails on 3.10 only. `test_known_limit` isn't one of the bugs: it shows a limit of the patch.
- **With the patch**, on 3.14 and on 3.10, all 416 existing tests pass, with the one change described above, and all of
  `repro.py` and `check_fix.py`. pyright 1.1.394 and `ruff format --check` report nothing new.

`check_fix.py` cancels `connect()`, `disconnect()` and `move_to()` at every turn of the event loop, once and twice. It
raises errors from every send, open and close, calls the API from event handlers, from `after` and from the websocket
hook, and uses a `VoiceClient` subclass and another `VoiceProtocol`. It also changes the order of the events, moves the
bot to a new server mid-join, and runs 40 random programs.

## What the model covers

One guild, two channels, and tasks that call `connect()`, `move_to()` (with and without a timeout), `disconnect()` (with
and without `force`) and `Client.close()` on any client they still have. asyncio switches tasks only where an `await`
really waits, so one step of the model is what the library does between two of those. Any call can be cancelled wherever
it waits, except while the bot shuts down.

These can go wrong: a moderator kicks or moves the bot; a voice websocket closes; the voice server rejects a handshake or
can't be reached; the gateway can't send; Discord ignores a join; a send returns only after the answer has come. Discord
may or may not close the old websocket after a move.

`Fixed` names the bugs that are treated as fixed. `{}` is the code as it is.

**Bounds.** Two tasks and two clients: every bug here needs at most two of each. `MaxOps` is the number of calls and
`MaxFaults` that of things that go wrong. Every bug shows with at most four calls or two faults. The passing
configs go up to four calls without faults, three calls with one, two with two, and three clients. An earlier form of the
fairness assumptions, which was slower, also passed with one call and three faults (18,084 states). Four calls together
with faults were not tried.

## Assumptions TLC doesn't check

- Discord's events arrive in the order in which things happened, the state event before the server event.
- Joining the channel the bot is in already brings a state event but no server event. Leaving when it isn't in voice
  brings nothing. This was not checked against the real Discord.
- Timeouts, and the 1 to 7 s sleep after a rejected first handshake, are longer than events take to arrive.
- The sleeps before reconnecting grow (`ExponentialBackoff` does that), so at some point one outlasts the events that are
  on their way.
- What can go on does go on, and a handshake that stays possible works in the end. Nothing forces a call or a fault.

## Looked like bugs, but aren't

- **A client that reconnects forever.** Each attempt can use the token of a server event from before the last leave, and
  be rejected. That needs every sleep to be shorter than the events' way, and the sleeps grow. One attempt can be lost
  this way.
- **`connect()` says "Already connected" while an old client is still disconnecting.** That is intended: there is one
  client per guild. Waiting for `disconnect()` avoids it.
- **`move_to()` without a timeout waits as long as the client reconnects.** That is what no timeout means.
- **A move that times out may still happen.** The documentation says so.

## Left out

- The DAVE encryption session, the audio player and the thread that reads packets. Each has its own model.
- What makes a websocket close, and which close codes the runner reconnects for. `VoiceReconnect.tla` in the Ducky
  project covers that.
- `connect()` while `Client.close()` runs, and `Client.close()` called twice.
- Changing the guild or deleting the channel, and a gateway that reconnects with a new session.
- Several guilds. They share nothing but the gateway and its rate limit.
