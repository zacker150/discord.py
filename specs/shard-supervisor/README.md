# Shard supervisor: launch, reconnect, disconnect, close

A TLA+ model of how `discord.AutoShardedClient` (`discord/shard.py`) keeps its shards connected. TLC, the TLA+ model
checker, tries every order in which the tasks, the user, Discord and the network can act.

The code has 24 bugs. The model finds 23 of them, and all 24 also happen in the real library. With all of them fixed, TLC
finds no error within the limits listed under [Results](#results).

The proposed fixes build on those of the [gateway client model](#the-gateway-patch).

## How it works

- A big bot splits its servers over several connections to Discord, called **shards**. Each is one WebSocket.
- Each shard has a **worker** task that reads its socket. When the socket fails, the worker puts an event in a queue that
  all shards share, and ends.
- The **supervisor** is `AutoShardedClient.connect()`. It launches the shards one by one. Then it takes events from the
  queue, one at a time, and connects that shard again. A fatal event closes the bot.
- The user can call `disconnect()`, `connect()` and `reconnect()` on a shard at any time, through `ShardInfo`.
- `close()` ends everything. `clear()` makes a closed client usable again. That starts a new **opening** of the client.

## What is modeled

| Part of the model | Code in `discord/shard.py` |
| --- | --- |
| `LaunchOk`, `LaunchFails`, `LaunchRetries` | `launch_shards`, `launch_shard` |
| `SupTakesEvent`, `SupLocks`, `SupClosed`, `CancelConnect` | the loop in `connect` |
| `AttemptOk`, `AttemptErrors`, `AttemptDropped`, `AttemptAfterClose`, `AttemptBackoffEnds` | `Shard.reidentify`, `Shard.reconnect`, `Shard._handle_disconnect` |
| `SocketFails`, `SocketGone`, `WorkerLoops`, `LogsIn`, `BackoffEnds` | `Shard.worker` |
| `UserCalls`, `UserLocks`, `UserShuts`, `UserDisconnected`, `UserCancelled` | `ShardInfo.disconnect`, `reconnect`, `connect` |
| `UserCloses`, `ExitCloses`, `CloseShards`, `CloseRaises`, `CloseWaitsForItself`, `CloseHttp`, `CloseEnds`, `CancelClose` | `close`, and `Client.__aexit__` |
| `Reopens` | `Client.clear` at any moment after `close()` was called, then `start` |
| `HeartbeatTimeout` | `KeepAliveHandler.run`, which closes a socket that nobody reads |

Everything here runs on one event loop thread. So an action runs from one `await` that really suspends to the next. The
constant `Fixed` names the bugs that are treated as fixed, so the same model describes the current code (`{}`) and the
proposed one (all of them). One WebSocket connection is a single step here: the gateway client model covers its inside.

## Properties

| Property | In plain words |
| --- | --- |
| `OneSocketPerShard` | A shard never has two open sockets. |
| `OneWorkerPerShard` | A shard never has two worker tasks. |
| `NoOrphans` | An open socket has somebody reading it, unless the client is closing. |
| `NoSelfInflictedStop` | `connect()` never ends because of an exception that the library caused itself. |
| `NoHiddenError` | If `connect()` stops for a lost connection, it raises the error. |
| `CloseCalledOnce` | `connect()` doesn't call `close()` on a client that is already being closed. |
| `DisconnectSticks` | A shard that the user disconnected stays down until the user connects it. |
| `FailuresArePaced` | After an attempt that didn't log in, there is a pause before the next one. |
| `ReconnectFalseHolds` | With `reconnect=False`, a lost connection isn't dialled again. |
| `ResumeHasSession` | A RESUME always names a session. |
| `NobodyWaitsForAnothersBackoff` | The supervisor never sleeps for one shard while another needs it, nor after `close()` is done. |
| `OldConnectIsQuiet` | A `connect()` from before `clear()` doesn't touch the reopened client. |
| `OldShardIsQuiet` | Nor does a `ShardInfo` from before `clear()`. |
| `OpenClientWorks` | A client that nobody closed keeps its HTTP session. |
| `NothingLeftOpen` | When the client is closed and all calls have ended, the library has closed every socket. |
| `BoundsAreEnough`, `TypeOK` | Checks on the model itself: it never runs out of ids, and its variables make sense. |
| `LaunchFinishes` (liveness) | Every shard gets launched, unless the client stops. |
| `ShardsComeBack` (liveness) | A shard that should be up, and that Discord lets log in, gets logged in again, whatever the others do. |
| `FatalErrorsEndConnect` (liveness) | A fatal error ends `connect()`. |
| `CancelEndsConnect` (liveness) | Cancelling `connect()` ends it. |
| `CloseEndsConnect` (liveness) | After `close()` is called, `connect()` returns. |
| `CloseFinishes` (liveness) | After `close()` is called, closing finishes. |
| `UserCallsEnd` (liveness) | Every call on a `ShardInfo` returns. |

Liveness needs fairness: an assumption about what surely happens in the end. The model assumes that ready tasks run, sleeps
end, every attempt ends one way or the other (there is a 60 s timeout), and `asyncio.Lock` serves in turn. A launch that is
retried forever succeeds in the end. So does an attempt for a `Healthy` shard, unless it goes to a resume URL that is dead.
Nothing is assumed about the other shards: they may fail forever. Nothing says when sockets fail, users call or `close()`
comes.

## Bugs

"Severity" is about a bot in production. Lines are in `discord/shard.py`, release `6a4a72e4`. Every bug except
`PresenceDuringLaunch` has a config with its own name, which fixes all the others and fails with the property given here.
Every bug has at least one test in `repro/` that names it.

| Bug | What happens | Where | Trigger | Property | Severity |
| --- | --- | --- | --- | --- | --- |
| `ReconnectErrorKillsBot` | The whole bot stops: `connect()` raises `ReconnectWebSocket`. | 216-228 | A shard reconnects after a backoff, or by a user call, and Discord drops the new socket before HELLO. | `NoSelfInflictedStop` | high |
| `ConcurrentConnects` | A shard gets two sockets. Then two workers read the same one, and the whole bot stops with `RuntimeError: Concurrent call to receive() is not allowed`. | 188-228, 271-288 | A user call connects a shard while the supervisor, or another user call, does so too. | `OneSocketPerShard` | high |
| `StaleEvent` | An event from before the user's `connect()` replaces the healthy socket, which stays open, or brings back a shard that the user disconnected. | 533-536 | The user connects a lost shard before the supervisor gets to its event. | `DisconnectSticks` | high |
| `LaunchIgnoresClose` | `connect()` retries the launch forever, so the program doesn't exit. | 486-489 | `close()` before all shards are launched. | `CloseEndsConnect` | high |
| `SwallowedCancel` | Cancelling `connect()` does nothing. The first Ctrl+C is ignored too. | 209, 223 | The cancellation comes while the supervisor connects a shard. | `CancelEndsConnect` | high |
| `CancelledCloseStopsHalfway` | Closing stops halfway. `is_closed()` is true, but `connect()` never ends. | 549, 563 | `wait_for(client.close(), ...)` runs out, for example while voice disconnects. | `CloseEndsConnect` | high |
| `CancelledCallLosesShard` | The shard stays down for good. | 209, 223, 276-288 | A `connect()` or `reconnect()` on a shard is cancelled, for example by a timeout. | `ShardsComeBack` | high |
| `BackoffInSupervisor` | The supervisor sleeps for up to 1024 s. Meanwhile no other lost shard comes back, and `connect()` doesn't end after `close()`. | 168, 204, 222 | An attempt for one shard fails. | `NobodyWaitsForAnothersBackoff` | high |
| `DeadResumeUrl` | The shard tries the same dead resume URL forever and never the default gateway. | 197, 205-208 | The resume host accepts connections, but drops them before login. A refused connection does lead to the default gateway. | `ShardsComeBack` | high |
| `NoBackoff` | The shard reconnects with no pause, as fast as the network allows. | 152-156, 175-178, 205-208 | Discord drops each connection before login. | `FailuresArePaced` | medium |
| `QueueStarvation` | A shard that keeps failing keeps another one from getting a turn. Events have strict priorities, and with four or more of the same priority Python's heap doesn't serve them in turn. | 89, 517 | One shard loses its session, or gets a fatal error, while another one fails over and over. With `NoBackoff` fixed this is a delay, not forever. | `ShardsComeBack` | medium |
| `LaunchRecursion` | `connect()` dies with `RecursionError` after about 950 attempts, 80 minutes or more. | 489 | A long outage while the bot starts: every retry nests one call deeper. | `NoSelfInflictedStop` | medium |
| `ResumeWithoutSession` | The shard sends RESUME with `session_id: null`. How Discord answers is unknown. | 196-199 | The connection is lost between IDENTIFY and READY. | `ResumeHasSession` | medium |
| `ErrorAfterClose` | `connect()` raises `RuntimeError: Session is closed` or an `AssertionError`, though the user closed the bot. Or it calls the bot's own `close()` a second time. | 524-539 | A user call connects a shard while the client closes. Or a fatal close code arrives meanwhile, with `reconnect=False`. | `NoSelfInflictedStop`, `CloseCalledOnce` | low |
| `ReconnectFalseIgnored` | `connect(reconnect=False)` reconnects anyway, and retries the launch forever. `Client` raises instead. | 175, 205, 486 | A connection is lost, or a launch attempt fails. | `ReconnectFalseHolds` | medium |
| `HiddenError` | `connect(reconnect=False)` returns as if the bot was closed on purpose. `Client` raises the error. | 527-532 | The attempt after a RECONNECT fails with anything but a `ConnectionClosed`. | `NoHiddenError` | low |
| `CloseStopsOnError` | No shard is closed and `connect()` never ends, but `is_closed()` is true. | 552 | A `Translator.unload` raises, or awaits `client.close()`. | `CloseEndsConnect` | low |
| `SocketOpenedDuringClose` | The new socket is only cut off, not closed, and its heartbeat thread goes on for up to one interval. | 202, 220, 485, 554 | A shard connects in the few event loop rounds after `close()` listed the shards. | `NothingLeftOpen` | low |
| `OrphanConnection` | The old connection stays open, and its thread keeps sending heartbeats, until it notices a failed send or a minute of silence. | 179-181 | A send fails inside `poll_event`, for example the answer to a heartbeat request. | `NoOrphans` | low |
| `CancelledDisconnect` | Nobody reads the shard any more, but its socket stays open and `is_closed()` is false. | 134-136 | `disconnect()` is cancelled in the first event loop round after its call. | `NoOrphans` | low |
| `OldOpeningSurvives` | Two `connect()` loops run for one client and share its queue. | 519-541 | `close()`, `clear()` and `start()` while the old `connect()` is still in a `before_identify_hook`. | `OldConnectIsQuiet` | low |
| `OldShardSurvives` | The shard gets a second socket that nothing closes. | 216, 271-288 | `connect()` on a `ShardInfo` from before `clear()`. | `OldShardIsQuiet` | low |
| `ClearDuringClose` | The old closing goes on in the reopened client. It closes the new shards and the new HTTP session, and ends the new `connect()`, while `is_closed()` is false. | 554-564, `client.py:827` | `clear()` and `start()` while `close()` still runs in another task, for example while voice disconnects. | `OpenClientWorks` | low |
| `PresenceDuringLaunch` | `change_presence()` raises `RuntimeError: dictionary changed size during iteration`. | 617 | A shard is launched while `change_presence()` waits for the send limit. | not in the model | low |

`CloseWaitsForItself` isn't in this table because the code as written doesn't have it. The `asyncio.shield` that fixes
`CancelledCloseStopsHalfway` would add it: a `Translator.unload` that awaits `client.close()` would make the closing wait for
itself forever. It has a config and a fix like the others.

Reopening after `close()` has finished works only with the gateway patch, so `OldOpeningSurvives` and `OldShardSurvives` can't be
reached in the release today. Their tests put the missing piece in place.

### Smallest fixes

The model's `Is(...)` branches describe exactly these.

| Bug | Fix |
| --- | --- |
| `ReconnectErrorKillsBot` | `reconnect()` catches `ReconnectWebSocket` as `reidentify()` does. Both share one method now. |
| `ConcurrentConnects` | One lock per shard, held while connecting. A `connect()` looks again whether the shard is open once it has the lock. |
| `StaleEvent` | An event remembers its connection. The supervisor skips it if the shard has another one by now. |
| `LaunchIgnoresClose` | Loop until the client is closing, and let `close()` end the 5 s pause. |
| `SwallowedCancel` | Remove both `except asyncio.CancelledError: return`. |
| `CancelledCloseStopsHalfway` | Await the closing task through `asyncio.shield`. This needs `CloseWaitsForItself` below. |
| `CancelledCallLosesShard` | On cancellation, queue a reconnect for the shard, then raise. |
| `BackoffInSupervisor` | Back off in the shard's own task. `close()` and user calls already cancel that task. |
| `DeadResumeUrl` | After a connection that didn't log in, go to the default gateway, still as a RESUME. |
| `NoBackoff` | After a connection that didn't log in, back off before the event is queued. |
| `QueueStarvation` | A plain `asyncio.Queue`: first come, first served. |
| `LaunchRecursion` | A loop instead of a recursive call. |
| `ResumeWithoutSession` | IDENTIFY if there is no session ID. |
| `ErrorAfterClose` | Return if the client is closing after `queue.get()` returns. |
| `ReconnectFalseIgnored` | A lost connection closes the client and raises, also during launch. |
| `HiddenError` | Raise every error except a `ConnectionClosed` with code 1000. |
| `CloseStopsOnError` | Put the rest of `_close` in a `finally`. |
| `SocketOpenedDuringClose` | After connecting, close the new socket if the client is closing. |
| `OrphanConnection` | The worker closes its connection when it ends with an error. |
| `CancelledDisconnect` | Close the socket in a shielded task. |
| `OldOpeningSurvives` | `connect()` and the launch keep the "closing" token of their own opening, which the gateway patch adds. |
| `OldShardSurvives` | So does a `Shard`. `clear()` also forgets the old shards, but only after a completed `close()`. |
| `ClearDuringClose` | `clear()` raises `ClientException` while the closing runs, and changes nothing. The gateway patch does that. |
| `PresenceDuringLaunch` | Iterate over a copy. |
| `CloseWaitsForItself` | `close()` returns at once if the closing task itself calls it. |

`repro/proposed_fixes.patch` has all of them as one change to `discord/shard.py`, and one line in `discord/client.py`. It
isn't applied.

### The gateway patch

`proposed_fixes.patch` applies on top of `specs/gateway-client/repro/proposed_fixes.patch` from commit `9eb84aae` of
`tla/gateway-client`. It needs these parts of it: a `Client.clear` that raises while the client is closing, the closing
token `_Closing`, `DiscordWebSocket._logged_in`, `ReconnectWebSocket.lost`, and `from_client` closing its socket when it
fails.

The line in `client.py` corrects that patch for sharded clients. For them, `dispatch()` between `clear()` and `start()` works
today. With the gateway patch alone it raises `AttributeError`, because `clear()` takes `Client.loop` away.

`AutoShardedClient` has its own `connect()` and `close()`, so that patch's fixes in `client.py` don't reach it. This is where
each of its bugs stands for sharded clients:

| Bug there | Here |
| --- | --- |
| `DeadResumeUrl`, `NoBackoff`, `ResumeWithoutSession`, `OrphanConnection`, `ReconnectFalseIgnored` | The same names. The gateway patch fixes `ReconnectFalseIgnored` for lost connections, this one also for the launch. |
| `CancelledClose`, `CloseStepRaises` | `CancelledCloseStopsHalfway`, `CloseStopsOnError` |
| `BackoffIgnoresClose` | `BackoffInSupervisor`, `LaunchIgnoresClose` |
| `CloseCalledTwice` | `ErrorAfterClose` |
| `OldLoopSurvivesClear`, `OldLoopDisturbsNew` | `OldOpeningSurvives`, `OldShardSurvives` |
| `ClearDuringClose` | The same name. The gateway patch fixes it. |
| `BareFallbackUrl`, `RefusedSessionLoop`, `CloseCodeLost`, `HeartbeatReplyQueued`, `ThreadOutlivesLoop`, `ReopenClosedConnector`, `ReopenWithoutLoop` | Fixed for sharded clients by the gateway patch. |
| `NoSocketYet`, `DispatchAfterClose`, `IdentifyAtResumeUrl`, `ReopenResumesOldSession`, `PrivilegedLeavesOpen` | Don't happen here. A shard exists only once it has a socket. `close()` here doesn't take the event loop away. A new session always starts at the default gateway. Reopening makes new shards. A 4014 closes the client before it raises. |

### What users would notice

- With `reconnect=False`, a failed launch attempt now closes the bot and raises. Before, it was retried forever.
- With `reconnect=False`, `connect()` raises for every lost connection. Before, it sometimes returned.
- `ShardInfo.connect()` and `reconnect()` return as soon as their attempt fails. Before, they first slept through the backoff.
  The shard keeps trying in the background, as before.
- If such a call is cancelled, the shard also keeps trying in the background.
- Two calls for one shard wait for each other. The second `connect()` then finds the shard connected and does nothing.
- After a connection that didn't log in, `shard_disconnect` is dispatched after the pause, not before.
- After `close()` and `clear()`, `shards` is empty until the shards are launched again, and an old `ShardInfo` stays closed.
- `clear()` raises `ClientException` while the client is closing.

### What stays the same

Four tests in `repro/` check this. They pass on the library as it is and with both patches.

- `clear()` on a client that was never closed only empties the cache. Its shards stay connected and listed, still reconnect,
  and a later `close()` closes them with code 1000.
- `dispatch()` from another thread, also one with its own event loop, runs the handler in the client's loop.
- `dispatch()` still works after `close()`, and after `clear()`.
- A connector from the user is never replaced.

## Results

Run from this directory (`tlc.py` is a wrapper that starts `tla2tools.jar` with a few workers):

```
python tlc.py -coverage 1 -lncheck final -config ShardSupervisor.cfg ShardSupervisor.tla      (and so on for each config)
python -m pytest -q repro                 (every bug against the installed library: 32 expected failures)
python -m pytest -q repro --runxfail      (with both patches applied: all 36 pass)
python repro/stress.py 60                 (random failures and user calls)
```

| Config | What is fixed | Result | Distinct states | Time |
| --- | --- | --- | --- | --- |
| `ShardSupervisor.cfg` | all fixed, 1 shard, 1 user call | no error | 9,797 (all) | 15 s |
| `NoReconnect.cfg` | the same with `reconnect=False` | no error | 10,604 (all) | 16 s |
| `TwoShards.cfg` | all fixed, 2 shards, of which 1 may fail forever | no error | 63,438 (all) | 44 s |
| `Reopen.cfg` | all fixed, 1 shard, close, clear and start again; liveness only of `ShardsComeBack` | no error | 129,545 (all) | 15 min 32 s |
| `ReopenCloses.cfg` | the same, only `CloseEndsConnect` | no error | 129,545 (all) | 33 min 52 s |
| `ReopenSafety.cfg` | the same with 1 user call, safety only | no error | 2,388,655 (all) | 2 min 47 s |
| `TwoUsersSafety.cfg` | all fixed, 1 shard, 2 user calls, safety only | no error | 60,305 (all) | 6 s |
| `TwoShardsSafety.cfg` | all fixed, 2 shards, 1 user call, safety only | no error | 1,273,520 (all) | 1 min 20 s |
| `Coverage.cfg` | nothing fixed, 1 shard, 1 user call, checks only `TypeOK` | no error | 1,095,341 (all) | 58 s |
| `AsWritten.cfg` | nothing fixed, 2 shards, 1 user call | `FailuresArePaced` fails | 36 | 2 s |
| `BackoffInSupervisor.cfg` | all but this one | `NobodyWaitsForAnothersBackoff` fails | 2,329 | 3 s |
| `CancelledCallLosesShard.cfg` | all but this one | `ShardsComeBack` fails | 9,533 | 4 s |
| `CancelledCloseStopsHalfway.cfg` | all but this one | `CloseEndsConnect` fails | 938 | 3 s |
| `CancelledDisconnect.cfg` | all but this one | `NoOrphans` fails | 112 | 2 s |
| `ClearDuringClose.cfg` | all but this one | `OpenClientWorks` fails | 384 | 2 s |
| `CloseStopsOnError.cfg` | all but this one | `CloseEndsConnect` fails | 1,345 | 3 s |
| `CloseWaitsForItself.cfg` | all but this one | `CloseFinishes` fails | 1,339 | 3 s |
| `ConcurrentConnects.cfg` | all but this one | `OneSocketPerShard` fails | 1,674 | 2 s |
| `DeadResumeUrl.cfg` | all but this one | `ShardsComeBack` fails | 567 | 3 s |
| `ErrorAfterClose.cfg` | all but this one | `NoSelfInflictedStop` fails | 2,698 | 2 s |
| `HiddenError.cfg` | all but this one | `NoHiddenError` fails | 553 | 2 s |
| `LaunchIgnoresClose.cfg` | all but this one | `CloseEndsConnect` fails | 1,025 | 3 s |
| `LaunchRecursion.cfg` | all but this one | `NoSelfInflictedStop` fails | 681 | 2 s |
| `NoBackoff.cfg` | all but this one | `FailuresArePaced` fails | 156 | 2 s |
| `OldOpeningSurvives.cfg` | all but this one | `OldConnectIsQuiet` fails | 529 | 2 s |
| `OldShardSurvives.cfg` | all but this one | `OldShardIsQuiet` fails | 2,030 | 2 s |
| `OrphanConnection.cfg` | all but this one | `NoOrphans` fails | 29 | 2 s |
| `QueueStarvation.cfg` | all but this one | `ShardsComeBack` fails | 72,240 | 14 s |
| `ReconnectErrorKillsBot.cfg` | all but this one | `NoSelfInflictedStop` fails | 641 | 2 s |
| `ReconnectFalseIgnored.cfg` | all but this one | `ReconnectFalseHolds` fails | 72 | 2 s |
| `ResumeWithoutSession.cfg` | all but this one | `ResumeHasSession` fails | 645 | 2 s |
| `SocketOpenedDuringClose.cfg` | all but this one | `NothingLeftOpen` fails | 600 | 2 s |
| `StaleEvent.cfg` | all but this one | `DisconnectSticks` fails | 17,693 | 3 s |
| `SwallowedCancel.cfg` | all but this one | `CancelEndsConnect` fails | 1,153 | 3 s |
| `BreaksBoundsAreEnough.cfg` | nothing fixed | `BoundsAreEnough` fails | 219,401 | 11 s |
| `BreaksCloseCalledOnce.cfg` | nothing fixed | `CloseCalledOnce` fails | 746 | 2 s |
| `BreaksFatalErrorsEndConnect.cfg` | all but `QueueStarvation` | `FatalErrorsEndConnect` fails | 72,240 | 15 s |
| `BreaksLaunchFinishes.cfg` | all fixed, but a launch need not ever succeed | `LaunchFinishes` fails | 1,025 | 3 s |
| `BreaksOneWorkerPerShard.cfg` | nothing fixed | `OneWorkerPerShard` fails | 1,918 | 2 s |
| `BreaksUserCallsEnd.cfg` | all fixed, but a lock need not ever be handed out | `UserCallsEnd` fails | 9,797 | 4 s |

"(all)" means that TLC visited every state the model can reach. For `Coverage.cfg`, that is every state in which no shard has
run out of ids. A run that breaks an invariant stops there, so its number of states varies a little. All numbers are with four
workers on a busy PC. In `Reopen.cfg` and `ReopenCloses.cfg`, nearly all the time goes into liveness.

**Every action is taken.** `Coverage.cfg` takes all but four. `SupLocks` and `UserLocks` only exist as fixes and are taken in
`ShardSupervisor.cfg`. `Reopens` is taken in `Reopen.cfg`, and `CloseWaitsForItself` in the config of that name. With
everything fixed, `AttemptBackoffEnds`, `SocketGone`, `CloseRaises`, `CloseWaitsForItself` and `UserShuts` can't happen: they
are parts of bugs.

**Every property can fail.** Each one is broken by a bug's config or by a `Breaks...` config, except `TypeOK`. That one fails
if a value is misspelled in an action. For `LaunchFinishes` and `UserCallsEnd`, the failing config drops a fairness assumption
instead of a fix: no bug here is known to break them.

**Bounds.**

- *Shards and user calls.* Two shards with one user call, or one shard with two. Both of these are safety only. Liveness is
  checked with one shard and one user call, and with two shards and none. Two shards with two user calls weren't tried.
- *Openings.* Two. With two, liveness is checked without user calls and only for `ShardsComeBack` and `CloseEndsConnect`.
- *Sockets and workers.* With everything fixed, four socket ids and two worker slots per shard are always enough:
  `BoundsAreEnough` holds. The code as it is leaks sockets without end (`OrphanConnection`), so no number is enough there.
- *Launch retries.* Two nested calls stand for the recursion limit in `LaunchRecursion`.

**The real library.** With both patches applied, the 416 tests of the library pass, and so do the 36 tests in `repro/`. The
44 cases in the gateway model's `repro/run.py` all end well. `stress.py` finds a problem in 0 of 60 runs, against 12 of 12 with
the library as it is. All of this was run on Python 3.14 only.

## Assumptions that TLC doesn't check

- aiohttp 3.14 behaves as read in its source: `close()` wakes a task that is inside `receive()`. Closing the session cuts
  every transport.
- A failed `from_client()` leaves no socket open. Today it can. The gateway patch fixes that.
- When `poll_event` raises, the socket is closed, unless a send failed. Both cases are modeled.
- A socket that is being closed counts as closed at once.
- Events of the same type are served in turn when at most three are waiting. Python's heap does that. With four or more it
  doesn't, which only `repro/` shows.
- The server in the reproductions is a local fake. No real Discord was contacted.

## Looked like bugs, but aren't

- **`disconnect()` on a shard that is down does nothing, and the shard comes back by itself.** That is documented: "If the
  shard is already disconnected this does nothing."
- **After a network error, a shard starts a new session instead of resuming.** `EventType.reconnect` exists for that. Only
  `Client` tries to resume first.
- **A leftover `clean_close` event after reopening.** If `connect()` ended because of a fatal error, the wake-up event of
  `close()` stays in the queue. It would end the next `connect()` at once. But with the gateway patch, logging in again
  always makes a new queue.
- **`connect()` raises `GatewayNotFound` if Discord can't be asked for the number of shards.** That is documented.
- **RECONNECT and INVALID_SESSION still reconnect with `reconnect=False`.** Only losses and timeouts count as failures.

## Known limits

These happen in the library as it is and with the proposed fixes.

- **Lost shards wait until every shard is launched**, and so does a fatal error. The supervisor starts after the launch.
  Launching and reconnecting at the same time would break Discord's limit on how fast a bot may IDENTIFY.
- **`close()` while `start()` still logs in or asks for the number of shards** makes `start()` raise
  `RuntimeError: Session is closed`. `Client` does the same during login.
- **A `before_identify_hook` that connects its own shard** waits for a lock that its own attempt holds. The 60 s timeout of
  the attempt should end that, which wasn't observed. Today the hook calls itself until a `RecursionError` stops the bot.
- **A cleanup that waits for another task, which in turn awaits `client.close()`, hangs forever.** The gateway model has the
  same limit.
- **`clear()` and `start()` without `close()`** leave two `connect()` loops and two connections per shard. `clear()` is
  documented to reopen a client, not to close it.
- **`change_presence()` without a `shard_id` stops at the first shard that is down**, and the shards after it aren't changed.

## Left out

- What happens inside one connection (the gateway client model), and READY and member chunking (`state.py`).
- Real time. A pause is a state that ends some time later, so TLC can't tell 5 s from 1024 s.
- Python before 3.12, where `wait_for` runs `from_client` in a task of its own.
- The exact priority of `EventType.close`: the model treats it like `terminate`.
- `disconnect` events that an old shard dispatches to a reopened client. The patch prevents them.
- More than one reopening.
- `clear()` on a client that nobody closed. It empties the cache, which the model doesn't have, so it would be a step that
  changes nothing. A test in `repro/` checks that the shards survive it.
