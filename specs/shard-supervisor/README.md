# Shard supervisor: launch, reconnect, disconnect, close

A TLA+ model of how `discord.AutoShardedClient` (`discord/shard.py`) keeps its shards connected. TLC, the TLA+ model
checker, tries every order in which the tasks, the user, Discord and the network can act.

The library at commit `6a4a72e4` has 27 bugs. The model finds 26 of them, and all 27 were reproduced with the real library.
With the fixes described [below](#fixes), TLC finds no error within the limits listed under [Results](#results).

Four more came up [later](#found-later).

The library here has all of these fixes.

The fixes build on those of the [gateway client model](#the-gateway-fixes).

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
| `Discovered`, `DiscoveryFails` | `launch_shards`, if no `shard_count` was given: Discord says how many shards to use |
| `SupTakesEvent`, `SupLocks`, `SupStopsWaiting`, `SupClosed`, `SupWaited`, `CancelConnect` | the loop in `connect` |
| `AttemptOk`, `AttemptFallsBack`, `AttemptErrors`, `AttemptDropped`, `AttemptAfterClose`, `AttemptBackoffEnds` | `Shard.reidentify`, `Shard.reconnect`, `Shard._handle_disconnect` |
| `SocketFails`, `SocketGone`, `WorkerLoops`, `LogsIn`, `BackoffEnds` | `Shard.worker` |
| `UserCalls`, `UserLocks`, `UserShuts`, `UserDisconnected`, `UserCancelled` | `ShardInfo.disconnect`, `reconnect`, `connect` |
| `ChangeStarts`, `ChangeWrites`, `Arrives`, `ChangeReturns`, `ChangeStops` | `AutoShardedClient.change_presence` |
| `UserCloses`, `ExitCloses`, `CloseShards`, `CloseRaises`, `CloseWaitsForItself`, `CloseHttp`, `CloseEnds`, `CancelClose` | `close`, and `Client.__aexit__` |
| `Reopens` | `Client.clear` at any moment after `close()` was called, then `start` |
| `HeartbeatTimeout` | `KeepAliveHandler.run`, which closes a socket that nobody reads, unless the heartbeat [was stopped](#assumptions-that-tlc-doesnt-check) |

Everything here runs on one event loop thread. So an action runs from one `await` that really suspends to the next. The
constant `Fixed` names the bugs that are treated as fixed: `{}` is the library at commit `6a4a72e4`, and all of them is the
library with the fixes. One WebSocket connection is a single step here: the gateway client model covers its inside.

Two constants switch on parts that most configs leave out. `Auto` lets the client ask Discord for the number of shards, and
`Changers` are tasks that each call `change_presence()` once, for one shard or for all.

## Properties

| Property | In plain words |
| --- | --- |
| `OneSocketPerShard` | A shard never has two open sockets. |
| `OneWorkerPerShard` | A shard never has two worker tasks. |
| `NoOrphans` | An open socket has somebody reading it, unless the client is closing. |
| `NoSelfInflictedStop` | `connect()` never ends because of an exception that the library caused itself. |
| `NoHiddenError` | If `connect()` stops for a lost connection, it raises the error. |
| `CloseCalledOnce` | `connect()` doesn't call `close()` on a client that is already being closed. |
| `ReturnMeansClosed` | When `connect()` returns, the closing has ended, so `clear()` can follow. |
| `DisconnectSticks` | A shard that the user disconnected stays down until the user connects it. |
| `FailuresArePaced` | After an attempt that didn't log in, there is a pause before the next one, and `connect()` doesn't cut it short. |
| `ReconnectFalseHolds` | With `reconnect=False`, a lost connection isn't dialled again. |
| `ResumeHasSession` | A RESUME always names a session. |
| `ResumeUrlIsKept` | A shard that is up knows the resume URL of its session, so its next RESUME goes there. |
| `SessionsAreKept` | A session is given up only when Discord says so, or when the user closes the connection. |
| `NobodyWaitsForAnothersBackoff` | The supervisor never sleeps for one shard while another needs it, nor after `close()` is done. |
| `OldConnectIsQuiet` | A `connect()` from before `clear()` doesn't touch the reopened client. |
| `OldShardIsQuiet` | Nor does a `ShardInfo` from before `clear()`. |
| `CountIsLaunched` | `shard_count` is the number of shards that the client launches. The client uses it to find the shard of a guild. |
| `PresenceIsCurrent` | When no `change_presence()` is under way, `guild.me` shows the presence that Discord has. |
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

A minute is a long time for a client that is closed. So in `UserCallsHang.cfg` and `LockWaitIgnoresClose.cfg`, a call on a
`ShardInfo` may stop forever in the middle, and the client still has to stop and close.

## Bugs

This is the library at commit `6a4a72e4`, and the line numbers are the ones there, in `discord/shard.py` if there is no other
name. "Severity" is about a bot in production. Every bug except `PresenceDuringLaunch` has a config with its own name, which
fixes all the others and fails with the property given here. The tests of a bug come with its fix, and are under its name in
`tests/test_shard_supervisor.py`.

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
| `ResumeUrlForgotten` | Every later RESUME of the session goes to the default gateway. | 196-199 | The resume URL answers with a server error (5xx), and the fallback to the default gateway is dropped before READY. | `ResumeUrlIsKept` | medium |
| `NoBackoff` | The shard reconnects with no pause, as fast as the network allows. | 152-156, 175-178, 205-208 | Discord drops each connection before login. | `FailuresArePaced` | medium |
| `QueueStarvation` | A shard that keeps failing keeps another one from getting a turn. Events have strict priorities, and with four or more of the same priority Python's heap doesn't serve them in turn. | 89, 517 | One shard loses its session, or gets a fatal error, while another one fails over and over. With `NoBackoff` fixed this is a delay, not forever. | `ShardsComeBack` | medium |
| `LaunchRecursion` | `connect()` dies with `RecursionError` after about 950 attempts, 80 minutes or more. | 489 | A long outage while the bot starts: every retry nests one call deeper. | `NoSelfInflictedStop` | medium |
| `ResumeWithoutSession` | The shard sends RESUME with `session_id: null`. Discord [refuses that at once](https://github.com/zacker150/discord.py/blob/master/specs/discord-behaviour.md#4-a-wrong-resume-gives-invalid_session-not-a-close-code) with INVALID_SESSION, so the login comes one connection and one pause later. | 196-199 | The connection is lost between IDENTIFY and READY. | `ResumeHasSession` | medium |
| `ErrorAfterClose` | `connect()` raises `RuntimeError: Session is closed` or an `AssertionError`, though the user closed the bot. Or it calls the bot's own `close()` a second time. | 524-539 | A user call connects a shard while the client closes. Or a fatal close code arrives meanwhile, with `reconnect=False`. | `NoSelfInflictedStop`, `CloseCalledOnce` | low |
| `ReconnectFalseIgnored` | `connect(reconnect=False)` reconnects anyway, and retries the launch forever. `Client` raises instead. | 175, 205, 486 | A connection is lost, or a launch attempt fails. | `ReconnectFalseHolds` | medium |
| `HiddenError` | `connect(reconnect=False)` returns as if the bot was closed on purpose. `Client` raises the error. | 527-532 | The attempt after a RECONNECT fails with anything but a `ConnectionClosed`. | `NoHiddenError` | low |
| `CloseStopsOnError` | No shard is closed and `connect()` never ends, but `is_closed()` is true. | 552 | A `Translator.unload` raises, or awaits `client.close()`. | `CloseEndsConnect` | low |
| `SocketOpenedDuringClose` | The new socket is only cut off, not closed, and its heartbeat thread goes on for up to one interval. | 202, 220, 485, 554 | A shard connects in the few event loop rounds after `close()` listed the shards. | `NothingLeftOpen` | low |
| `OrphanConnection` | The old connection stays open, and its thread keeps sending heartbeats, until it notices a failed send or a minute of silence. | 179-181 | A send fails inside `poll_event`, for example the answer to a heartbeat request. | `NoOrphans` | low |
| `CancelledDisconnect` | Nobody reads the shard any more, but its socket stays open and `is_closed()` is false. That lasts until a `reconnect()`: the heartbeat has stopped, too, and nobody notices when Discord ends the connection. | 134-136 | `disconnect()` is cancelled in the first event loop round after its call. | `NoOrphans` | low |
| `OldOpeningSurvives` | Two `connect()` loops run for one client and share its queue. | 519-541 | `close()`, `clear()` and `start()` while the old `connect()` is still in a `before_identify_hook`. | `OldConnectIsQuiet` | low |
| `OldShardSurvives` | The shard gets a second socket that nothing closes. | 216, 271-288 | `connect()` on a `ShardInfo` from before `clear()`. | `OldShardIsQuiet` | low |
| `SessionGivenUp` | The shard starts a new session though Discord still has the old one. It misses the events in between, fills its cache again, and uses up one of the bot's daily session starts. | 169, 216-220 | A network error, a failed attempt, or a user call that connects a lost shard. | `SessionsAreKept` | medium |
| `ReturnsWhileClosing` | `connect()` returns while the client is still closing. A bot that restarts itself with `start()` and `clear()` then runs into `ClearDuringClose`. | 523 | `close()` in another task while a shard is launched or reconnects, for example while voice disconnects. | `ReturnMeansClosed` | low |
| `ClearDuringClose` | The old closing goes on in the reopened client. It closes the new shards and the new HTTP session, and ends the new `connect()`, while `is_closed()` is false. | 554-564, `client.py:827` | `clear()` and `start()` while `close()` still runs in another task, for example while voice disconnects. | `OpenClientWorks` | low |
| `PresenceDuringLaunch` | `change_presence()` raises `RuntimeError: dictionary changed size during iteration`. | 617 | A shard is launched while `change_presence()` waits for the send limit. | not in the model | low |

`CloseWaitsForItself`, `LockWaitIgnoresClose` and `PauseCutShort` aren't in this table because the library at that commit
doesn't have them. The fixes for other bugs would add them. Each has a config, a fix and tests like the others.

`CloseWaitsForItself` would come from the `asyncio.shield` for `CancelledCloseStopsHalfway`: a `Translator.unload` that awaits
`client.close()` would make the closing wait for itself forever.

`LockWaitIgnoresClose` would come from the lock for `ConcurrentConnects`: while a user call connects a shard, the supervisor may
wait for the lock of that shard. `close()` doesn't end the call, which can stay in a `before_identify_hook` until its 60 s
timeout. So `connect()` would return up to a minute after `close()`.

`PauseCutShort` would come from the event for `CancelledCallLosesShard`: a shard could have two events in the queue. After the
attempt for the first one failed, the second one would end the pause at once.

The fixes for `DeadResumeUrl` and `SessionGivenUp` would make `ResumeUrlForgotten` common. With them, a shard whose attempt
failed resumes at the default gateway. If that replaced the resume URL, the session would never use it again, because RESUMED
doesn't name one, only READY does. The model has both ways to this bug: this one, and the server error (`AttemptFallsBack`). Discord
asks for the resume URL: without it, an app "will experience disconnects at a higher rate than normal" ([Preparing to
Resume](https://docs.discord.com/developers/events/gateway#preparing-to-resume)).

Reopening after `close()` has finished works only with the gateway fixes. So `OldOpeningSurvives` and `OldShardSurvives` can't be
reached at that commit: another bug hides them.

### Found later

They have configs and tests like the others.

| Bug | What happens | Where | Trigger | Property | Severity |
| --- | --- | --- | --- | --- | --- |
| `OldDiscoveryCounts` | `shard_count` isn't the number of shards that run. The client then takes the wrong shard for a guild, or finds none, for example to join a voice channel or to load members. | `launch_shards` | No `shard_count` is given. The client is closed, cleared and started again while it asks Discord for the number. Discord's recommendation changes in between. | `CountIsLaunched` | low |
| `LatePresence` | `guild.me` shows an older presence than the one that Discord has. | `change_presence` | `change_presence()` for all shards waits at one of them, for up to a minute, because of the limit on sending. Meanwhile a shard that it has already done gets another presence or a new session, or the client is reopened. | `PresenceIsCurrent` | low |
| `OvertakenPresence` | `guild.me` shows an older presence than the one that Discord has, until the next change. `Client` has this, too. | `change_presence` | Two calls overlap, and the send of the first one returns last. aiohttp waits at the end of a send until its buffer is empty, but only once per 64 KiB. So the next send can return first. | `PresenceIsCurrent` | low |
| `PresenceOfOldConnection` | The same in a new session or a reopened client. `Client` has this, too. | `change_presence` | The send is still waiting when its connection is closed. aiohttp can then return from it without an error. | `PresenceIsCurrent` | low |
| `ForgetsAtLogin` | `guild.me` of a guild that arrives shows the presence of the login, and others see a later one. `Client` has this, too. | `DiscordWebSocket.identify` | The resume URL answers with a server error (5xx), the login at the default gateway fails before READY, and the old session goes on. | `PresenceIsCurrent` | low |

## Fixes

The model's `Is(...)` branches describe exactly these.

| Bug | Fix |
| --- | --- |
| `ReconnectErrorKillsBot` | `reconnect()` catches `ReconnectWebSocket` as `reidentify()` does. Both use the same code for an attempt. |
| `ConcurrentConnects` | One lock per shard, held while connecting. A `connect()` looks again whether the shard is open once it has the lock. This needs `LockWaitIgnoresClose` below. |
| `StaleEvent` | A shard remembers its newest event and forgets it when an attempt starts. The supervisor skips all others. |
| `LaunchIgnoresClose` | Loop until the client is closing, and let `close()` end the 5 s pause. |
| `SwallowedCancel` | Remove both `except asyncio.CancelledError: return`. |
| `CancelledCloseStopsHalfway` | Await the closing task through `asyncio.shield`. This needs `CloseWaitsForItself` below. |
| `CancelledCallLosesShard` | On cancellation, queue a reconnect for the shard, then raise. |
| `BackoffInSupervisor` | Back off in the shard's own task. `close()` and user calls already cancel that task. |
| `DeadResumeUrl` | After a connection that didn't log in, go to the default gateway, still as a RESUME. |
| `ResumeUrlForgotten` | Hand the resume URL to `from_client` with every attempt. It stays in `ws.gateway`, wherever the attempt goes. Once the shard has logged in, its next RESUME goes to the URL again. |
| `SessionGivenUp` | Every attempt resumes if there is a session. INVALID_SESSION, the close codes 4007 and 4009, and `disconnect()` or `reconnect()` on a connected shard end it. |
| `NoBackoff` | After a connection that didn't log in, back off before the event is queued. After a refused session, wait only 1 to 5 s, see [below](#the-pause-after-a-refused-session). |
| `QueueStarvation` | A plain `asyncio.Queue`: first come, first served. |
| `LaunchRecursion` | A loop instead of a recursive call. |
| `ResumeWithoutSession` | IDENTIFY if there is no session ID. The gateway fixes already do that. |
| `ErrorAfterClose` | Return if the client is closing after `queue.get()` returns. |
| `ReconnectFalseIgnored` | A lost connection closes the client and raises, also during launch. |
| `HiddenError` | Raise every error except a `ConnectionClosed` with code 1000. |
| `CloseStopsOnError` | Put each later step of `_close` in a `finally`. It also runs if the closing itself is cancelled, as at the end of `asyncio.run()`. |
| `SocketOpenedDuringClose` | After connecting, close the new socket if the client is closing. |
| `OrphanConnection` | The worker closes its connection when it ends with an error. It dispatches `shard_disconnect` first, because closing waits for Discord. |
| `CancelledDisconnect` | Close the socket in a shielded task, and dispatch `shard_disconnect` in a `finally`. |
| `OldOpeningSurvives` | `connect()` and the launch keep the "closing" token of their own opening, which the gateway fixes add. |
| `OldShardSurvives` | So does a `Shard`. `clear()` also forgets the old shards, but only after a completed `close()`. `Shard.worker()` no longer looks whether the client is closed: `close()` cancels it. |
| `ReturnsWhileClosing` | `connect()` waits for the closing before it returns, unless the closing itself called it. |
| `ClearDuringClose` | `clear()` raises `ClientException` while the closing runs, and changes nothing. The gateway fixes already do that. |
| `PresenceDuringLaunch` | Iterate over a copy. Change `guild.me` only in the guilds of the shards that got the presence. |
| `OldDiscoveryCounts` | Store the number only if this opening of the client hasn't been closed. |
| `LatePresence` | Change `guild.me` after each shard instead of once after the last. |
| `OvertakenPresence` | Number the presences of a connection. A call changes `guild.me` only if no later one has returned from its send. One that is still being sent can be lost. |
| `PresenceOfOldConnection` | ... and only if the shard, or the client, still has that connection. |
| `ForgetsAtLogin` | The presence and the count of a session stay until READY begins another one. [More](../gateway-limiter/README.md#changes-of-the-presence) |
| `CloseWaitsForItself` | `close()` returns at once if the closing task itself calls it. |
| `LockWaitIgnoresClose` | `close()` cancels the supervisor's wait for the lock. |
| `PauseCutShort` | The fix for `StaleEvent` covers it: only the newest event counts. |

### The pause after a refused session

After an outage a shard resumes, and Discord often answers with INVALID_SESSION, because the session has run out. Discord
works again by then. So the shard doesn't sleep once more at the level that its backoff reached during the outage, which is up
to 1024 s. It waits for a random time between 1 and 5 s and then starts a new session. The same holds for the close codes 4007
and 4009.

Discord's documentation names no pause here: "After disconnect, your app should create a new connection [...], then send an
Identify" ([Resuming](https://docs.discord.com/developers/events/gateway#resuming)). It used to say that the client "is expected
to wait a random amount of time—between 1 and 5 seconds" (`docs/topics/Gateway.md` at commit `b51c34f8` of
`discord/discord-api-docs`).

A session can be refused only once, so this can't become a loop. If Discord also refuses the new session, the shard backs off as
after any other failure, because Discord limits how many sessions a bot can start per day.

### Connections that are lost too soon

A shard has its own `GatewayBackoff`, as a `Client` has. It counts each connection that had logged in, once, when it ends. If
the connection held for long enough, the pauses start over. If it didn't, and the one before it didn't either, the shard pauses
before the next attempt, also after RECONNECT, INVALID_SESSION and a connection reset. A login has to hold for 86.4 s, because
Discord allows 1000 logins in 24 hours. A RESUME has to hold for as long as the longest possible pause so far, and never longer
than a login.

These pauses are like all others: they run in the shard's own task, before it asks the supervisor for the next attempt. So no
other shard waits for them, `close()` ends them, and a call on the `ShardInfo` replaces them. A connection that such a call
replaces isn't counted. In the model, a pause may or may not follow a connection that had logged in, since it has no real time.

### The gateway fixes

The library here also has the fixes of the [gateway client model](../gateway-client/README.md) and of the [ready and chunking
model](../ready-chunking/README.md). Those here need these parts of them: a `Client.clear` that raises while the client is
closing, the closing token `_Closing`, `DiscordWebSocket._logged_in`, `ReconnectWebSocket.lost`, and a `from_client` that
takes a `resume_url` and closes its socket when it fails.

`AutoShardedClient` has its own `connect()` and `close()`, so the fixes in `Client.connect` and `Client.close` don't reach it.
This is where each bug of that model stands for sharded clients:

| Bug there | Here |
| --- | --- |
| `DeadResumeUrl`, `ResumeUrlForgotten`, `NoBackoff`, `ResumeWithoutSession`, `OrphanConnection`, `ReconnectFalseIgnored` | The same names. The gateway fixes cover `ResumeWithoutSession`, and `ReconnectFalseIgnored` for lost connections. The fix here adds the launch. |
| `CancelledClose`, `CloseStepRaises` | `CancelledCloseStopsHalfway`, `CloseStopsOnError` |
| `ReturnsWhileClosing`, `CloseWaitsForItself` | The same names. |
| `BackoffIgnoresClose` | `BackoffInSupervisor`, `LaunchIgnoresClose` |
| `CloseCalledTwice` | `ErrorAfterClose` |
| `OldLoopSurvivesClear`, `OldLoopDisturbsNew` | `OldOpeningSurvives`, `OldShardSurvives` |
| `ClearDuringClose` | The same name. The gateway fixes cover it. |
| `BareFallbackUrl`, `RefusedSessionLoop`, `CloseCodeLost`, `CloseCodeOverwritten`, `HeartbeatReplyQueued`, `ThreadOutlivesLoop`, `ReopenClosedConnector`, `ReopenWithoutLoop` | Fixed for sharded clients by the gateway fixes. |
| `NoSocketYet`, `DispatchAfterClose`, `IdentifyAtResumeUrl`, `ReopenResumesOldSession`, `PrivilegedLeavesOpen` | Don't happen here. A shard exists only once it has a socket. `close()` here doesn't take the event loop away. A new session always starts at the default gateway. Reopening makes new shards. A 4014 closes the client before it raises. |

### Behavior that differs from `6a4a72e4`

- With `reconnect=False`, a failed launch attempt closes the client and raises. Before, it was retried forever.
- With `reconnect=False`, `connect()` raises for every lost connection. Before, it sometimes returned.
- `ShardInfo.connect()` and `reconnect()` return as soon as their attempt fails. Before, they first slept through the backoff.
  The shard keeps trying in the background, as before.
- If such a call is cancelled, the shard also keeps trying in the background.
- After a network error or a failed attempt, a shard resumes. So `shard_resumed` comes instead of `shard_connect` and
  `shard_ready`, the missed events are replayed, and the cache stays. This also holds for `connect()` and `reconnect()` on a
  shard that was lost. On a connected shard, `reconnect()` still starts a new session.
- Each shard retries on its own backoff, still one attempt at a time. During an outage a bot with several shards therefore
  dials more often than before, when one shard's backoff held up all others. Those attempts don't use up session starts.
- After a failed attempt, a shard resumes at the default gateway until it has logged in. If its resume URL is dead, it tries that
  URL once after each connection that worked, pauses, and then tries the default gateway.
- After an outage that outlasted the session, a shard sends one RESUME, which Discord refuses. It starts a new session 1 to 5 s
  later. Before, it did so without the RESUME and the pause.
- If the user connects a lost shard before the supervisor gets to it, there is no `shard_disconnect` for that loss. Before,
  it came late, together with a second socket.
- Two calls for one shard wait for each other. The second `connect()` then finds the shard connected and does nothing.
- After a connection that didn't log in, `shard_disconnect` is dispatched after the pause, not before.
- After `close()` and `clear()`, `shards` is empty until the shards are launched again, and an old `ShardInfo` stays closed.
- `clear()` raises `ClientException` while the client is closing.
- A `disconnect()` that is cancelled still closes the shard and dispatches `shard_disconnect`.
- After a send failed, a shard closes its connection before it connects again, and waits up to 30 s for Discord's answer to
  that. On a dead network it therefore comes back later than before. `Client` does the same.
- While the client closes, its shards are read until `close()` gets to them, as in `Client`. Before, each one stopped after the
  next message, and the events after that were lost.
- `connect()` and `start()` return only once the client is closed. `clear()` can follow at once.
- `change_presence()` changes `guild.me` in the guilds of the shards that got the presence, and in no others, as soon as
  each shard has sent it. Before, it did so after the last shard, also in the guilds of a shard that was launched meanwhile, and in
  none if one of the shards was down.

### What stays the same

The tests check this, too. It is the same with and without the fixes.

- `clear()` on a client that was never closed only empties the cache. Its shards stay connected and listed, still reconnect,
  and a later `close()` closes them with code 1000.
- `dispatch()` from another thread, also one with its own event loop, runs the handler in the client's loop.
- `dispatch()` still works after `close()`, and after `clear()`.
- A connector from the user is never replaced.
- `INVALID_SESSION` leads to a new session. On a connection that was logged in and held for long enough, neither that nor
  RECONNECT leads to a pause. See [below](#connections-that-are-lost-too-soon).
- Without a failed attempt, every RESUME goes to the resume URL.

## Results

Run from this directory, with `tla2tools.jar` from the TLA+ tools in it. The configs of `LoginSpacing.tla` are [further down](#logins-close-together).

```
java -cp tla2tools.jar tlc2.TLC -config ShardSupervisor.cfg -lncheck final ShardSupervisor.tla
java -cp tla2tools.jar tlc2.TLC -config AsWritten.cfg -lncheck final ShardSupervisor.tla
java -cp tla2tools.jar tlc2.TLC -config StaleEvent.cfg -lncheck final ShardSupervisor.tla   (and so on for each config)
python repro/stress.py 60      (random failures and user calls on the library here)
```

| Config | What is fixed | Result | Distinct states | Time |
| --- | --- | --- | --- | --- |
| `ShardSupervisor.cfg` | all fixed, 1 shard, 1 user call | no error | 6,304 (all) | 13 s |
| `NoReconnect.cfg` | the same with `reconnect=False` | no error | 7,119 (all) | 13 s |
| `TwoShards.cfg` | all fixed, 2 shards, of which 1 may fail forever | no error | 47,720 (all) | 28 s |
| `Reopen.cfg` | all fixed, 1 shard, close, clear and start again; liveness only of `ShardsComeBack` | no error | 108,120 (all) | 12 min 7 s |
| `ReopenCloses.cfg` | the same, only `CloseEndsConnect` | no error | 108,120 (all) | 25 min 54 s |
| `ReopenSafety.cfg` | the same with 1 user call, safety only | no error | 1,379,428 (all) | 1 min 3 s |
| `TwoUsersSafety.cfg` | all fixed, 1 shard, 2 user calls, safety only | no error | 25,300 (all) | 5 s |
| `TwoShardsSafety.cfg` | all fixed, 2 shards, 1 user call, safety only | no error | 527,408 (all) | 24 s |
| `Discovery.cfg` | all fixed, Discord says 1 or 2 shards, close, clear and start again, as long as the number can change; safety only | no error | 48,876 (all) | 19 s |
| `Presence.cfg` | all fixed, 2 shards, 2 calls of `change_presence()`, safety only | no error | 45,493,808 (all) | 1 h 3 min |
| `PresenceReopen.cfg` | all fixed, 1 shard, 2 calls of `change_presence()`, close, clear and start again, safety only | no error | 20,442,624 (all) | 42 min 50 s |
| `UserCallsHang.cfg` | all fixed, 1 shard, 1 user call that may stop forever; only liveness | no error | 6,304 (all) | 9 s |
| `Coverage.cfg` | nothing fixed, 1 shard, 1 user call, checks only `TypeOK` | no error | 1,451,365 (all) | 46 s |
| `AsWritten.cfg` | nothing fixed, 2 shards, 1 user call | `FailuresArePaced` fails | 22 | 5 s |
| `BackoffInSupervisor.cfg` | all but this one | `NobodyWaitsForAnothersBackoff` fails | 2,493 | 6 s |
| `CancelledCallLosesShard.cfg` | all but this one | `ShardsComeBack` fails | 5,890 | 6 s |
| `CancelledCloseStopsHalfway.cfg` | all but this one | `CloseEndsConnect` fails | 814 | 5 s |
| `CancelledDisconnect.cfg` | all but this one | `NoOrphans` fails | 77 | 4 s |
| `ClearDuringClose.cfg` | all but this one | `OpenClientWorks` fails | 247 | 4 s |
| `CloseStopsOnError.cfg` | all but this one | `CloseEndsConnect` fails | 1,152 | 5 s |
| `CloseWaitsForItself.cfg` | all but this one | `CloseFinishes` fails | 1,132 | 5 s |
| `ConcurrentConnects.cfg` | all but this one | `OneSocketPerShard` fails | 1,026 | 5 s |
| `DeadResumeUrl.cfg` | all but this one | `ShardsComeBack` fails | 588 | 5 s |
| `ErrorAfterClose.cfg` | all but this one | `NoSelfInflictedStop` fails | 2,298 | 4 s |
| `HiddenError.cfg` | all but this one | `NoHiddenError` fails | 255 | 4 s |
| `LaunchIgnoresClose.cfg` | all but this one | `CloseEndsConnect` fails | 866 | 5 s |
| `LaunchRecursion.cfg` | all but this one | `NoSelfInflictedStop` fails | 712 | 5 s |
| `LockWaitIgnoresClose.cfg` | all but this one, 1 user call that may stop forever | `CloseEndsConnect` fails | 5,970 | 7 s |
| `NoBackoff.cfg` | all but this one | `FailuresArePaced` fails | 11 | 4 s |
| `OldOpeningSurvives.cfg` | all but this one | `OldConnectIsQuiet` fails | 456 | 5 s |
| `OldShardSurvives.cfg` | all but this one | `OldShardIsQuiet` fails | 1,579 | 7 s |
| `OrphanConnection.cfg` | all but this one | `NoOrphans` fails | 19 | 7 s |
| `PauseCutShort.cfg` | all but this one | `FailuresArePaced` fails | 1,452 | 5 s |
| `QueueStarvation.cfg` | all but this one | `ShardsComeBack` fails | 49,367 | 17 s |
| `ReconnectErrorKillsBot.cfg` | all but this one | `NoSelfInflictedStop` fails | 326 | 5 s |
| `ReconnectFalseIgnored.cfg` | all but this one | `ReconnectFalseHolds` fails | 18 | 5 s |
| `ResumeUrlForgotten.cfg` | all but this one | `ResumeUrlIsKept` fails | 578 | 4 s |
| `ResumeWithoutSession.cfg` | all but this one | `ResumeHasSession` fails | 520 | 4 s |
| `ReturnsWhileClosing.cfg` | all but this one | `ReturnMeansClosed` fails | 78 | 5 s |
| `SessionGivenUp.cfg` | all but this one | `SessionsAreKept` fails | 332 | 5 s |
| `SocketOpenedDuringClose.cfg` | all but this one | `NothingLeftOpen` fails | 280 | 5 s |
| `StaleEvent.cfg` | all but this one | `DisconnectSticks` fails | 11,785 | 6 s |
| `SwallowedCancel.cfg` | all but this one | `CancelEndsConnect` fails | 968 | 5 s |
| `OldDiscoveryCounts.cfg` | all but this one | `CountIsLaunched` fails | 2,582 | 7 s |
| `LatePresence.cfg` | all but this one, 2 calls | `PresenceIsCurrent` fails | 43,179 | 18 s |
| `LatePresenceReopen.cfg` | all but this one, 1 call, close, clear and start again | `PresenceIsCurrent` fails | 23,768 | 6 s |
| `OvertakenPresence.cfg` | all but this one, 2 calls | `PresenceIsCurrent` fails | 3,294 | 4 s |
| `PresenceOfOldConnection.cfg` | all but this one, 2 calls | `PresenceIsCurrent` fails | 4,926 | 7 s |
| `PresenceOfOldConnectionReopen.cfg` | all but `PresenceOfOldConnection`, 1 call, close, clear and start again | `PresenceIsCurrent` fails | 1,681 | 5 s |
| `ForgetsAtLogin.cfg` | all but this one, 1 call | `PresenceIsCurrent` fails | 2,594 | 5 s |
| `BreaksBoundsAreEnough.cfg` | nothing fixed | `BoundsAreEnough` fails | 255,268 | 15 s |
| `BreaksCloseCalledOnce.cfg` | nothing fixed | `CloseCalledOnce` fails | 464 | 5 s |
| `BreaksFatalErrorsEndConnect.cfg` | all but `QueueStarvation` | `FatalErrorsEndConnect` fails | 49,367 | 20 s |
| `BreaksLaunchFinishes.cfg` | all fixed, but a launch need not ever succeed | `LaunchFinishes` fails | 866 | 6 s |
| `BreaksOneWorkerPerShard.cfg` | nothing fixed | `OneWorkerPerShard` fails | 1,234 | 5 s |
| `BreaksUserCallsEnd.cfg` | all fixed, but a lock need not ever be handed out | `UserCallsEnd` fails | 5,970 | 7 s |

"(all)" means that TLC visited every state the model can reach. For `Coverage.cfg`, that is every state in which no shard has
run out of ids. For `Discovery.cfg`, it is every state in which `shard_count` isn't known or a `connect()` still asks for it. TLC
checks the next state after these too, but doesn't count it or go on from it. A run that breaks an invariant stops there, so its number of states varies a little. The runs without an
error had four workers and the others two, on a busy PC. In `Reopen.cfg` and `ReopenCloses.cfg`, nearly all the time goes into
liveness.

**Every action is taken.** `Coverage.cfg` takes all but six. `SupLocks`, `SupStopsWaiting`, `UserLocks` and `SupWaited`
only exist as fixes and are taken in `ShardSupervisor.cfg`. `Reopens` is taken in `Reopen.cfg`, and `CloseWaitsForItself`
in the config of that name. The steps of `Auto` and `Changers` are taken in `Discovery.cfg` and `Presence.cfg`. With everything fixed, `AttemptBackoffEnds`, `SocketGone`, `CloseRaises`,
`CloseWaitsForItself` and `UserShuts` can't happen: they are parts of bugs.

**Every property can fail.** Each one is broken by a bug's config or by a `Breaks...` config, except `TypeOK`. That one
fails if an action writes a misspelled value into any field of any variable. A misspelled value in a condition isn't
caught that way. Then the action is never taken, which the run with `-coverage 1` shows. For `LaunchFinishes` and
`UserCallsEnd`, the failing config drops a fairness assumption instead of a fix: no bug here is known to break them.

**Bounds.**

- *Shards and user calls.* Two shards with one user call, or one shard with two. Both of these are safety only. Liveness is
  checked with one shard and one user call, and with two shards and none. Two shards with two user calls weren't tried.
- *Openings.* Two. With two, liveness is checked without user calls and only for `ShardsComeBack` and `CloseEndsConnect`.
- *Sockets and workers.* With everything fixed, four socket ids and two worker slots per shard are always enough:
  `BoundsAreEnough` holds. Without the fixes sockets leak without end (`OrphanConnection`), so no number is enough there.
- *Number of shards.* `Discovery.cfg` stops once the number can't change any more. Two shards, close, clear and start again were
  not searched completely beyond that.
- *Presence.* With two shards, `change_presence()` is checked in one opening. With a second opening, only one shard was tried.
- *Launch retries.* Two nested calls stand for the recursion limit in `LaunchRecursion`.

**The real library.** `tests/test_shard_supervisor.py` runs real sharded clients against a fake Discord on 127.0.0.1
(`tests/fakes`). With all fixes:

- All tests in `tests/` pass on Python 3.10, 3.11, 3.12, 3.13 and 3.14 with aiohttp 3.14.5, on Windows.
- Each bug has at least one test that fails without its fix. One more test takes a client with three shards through its whole
  life: launch, a shard that is dropped and resumes, an outage of all of them, a session that Discord refuses, close,
  `clear()` and start again.
- `repro/stress.py` finds a problem in 0 of 60 runs. Without the fixes made here it finds one in 8 of 8.
- Each part of the change to `discord/shard.py` was left out on its own, and a test fails then, with these exceptions. No known
  order of events needs them:
  - The check at the start of `launch_shards()`, which was there before.
  - `Shard._handle_disconnect()` doesn't report the error of a lost shard while the client closes. `connect()` ignores it anyway.
  - The loop in `launch_shard()`, and `Shard.reconnect()` once it has connected, look at the closing of their own opening. The
    checks are needed, but there they could also ask whether the client is closed now: nothing gets there after `clear()`.

## Logins close together

`ShardSupervisor` has an attempt to connect as one step, and no clock. So it takes for granted that two attempts never log in at
the same moment. That was wrong. A second module, `LoginSpacing.tla`, has only the logins, and time in ticks of half a second.
It models `Client.before_identify_hook`.

Discord takes one IDENTIFY in 5 seconds from most bots, and refuses the next one with INVALID_SESSION. The launch, the supervisor and each
call on a `ShardInfo` used to sleep for 5 seconds on their own. Two that began together also ended together.

| Bug | What happens | Trigger | Property | Severity |
| --- | --- | --- | --- | --- |
| `LoginsTogether` | Discord refuses all but the first login. Each refused one still counts for the 1000 logins a day, and its shard comes back about 6 s later. | `reconnect()` on several shards at once, or during the launch. Or a client, also one without shards, that is closed, cleared and started again within 5 s of its last login. | `LoginsApart` | low |

**Fix.** The hook still sleeps for 5 seconds first. Then it takes its turn, and waits until the last login of this client is 5.5 seconds ago if it is
less than 5. `clear()` doesn't forget when that was. The half second is for the network: the later login can travel faster.
RESUME isn't limited and doesn't wait.

A bot's own `before_identify_hook` replaces all of this, as documented. One that calls the library's hook first and then does more is covered
as long as that takes less than 5 seconds.

| Property | In plain words |
| --- | --- |
| `LoginsApart` | Discord never gets a login less than 5 seconds after the one before. |
| `NoNeedlessWait` | Nobody waits longer than until the last login is 5.5 seconds ago. |
| `OneWaits` | Whoever waits for that moment has the lock. |
| `EverybodyGoes` (liveness) | Every login gets its turn or is cancelled, however often the others log in. |

| Config | What is different | Result | Distinct states | Time |
| --- | --- | --- | --- | --- |
| `Logins.cfg` | all fixed, 3 callers, safety only | no error | 24,787 | 3 s |
| `LoginsRestart.cfg` | the same, one caller is from before `clear()` | no error | 23,847 | 4 s |
| `LoginsLive.cfg` | all fixed, 2 callers, with liveness | no error | 1,660 | 5 s |
| `LoginsOwnHook.cfg` | the same, with a hook of the bot that goes on for up to 4.5 s | no error | 5,638 | 4 s |
| `LoginsTogether.cfg` | not fixed, 2 callers | `LoginsApart` fails | 278 | 2 s |
| `LoginsTogetherRestart.cfg` | not fixed, 1 caller that restarts the client | `LoginsApart` fails | 14 | 2 s |
| `LoginsNoTurns.cfg` | wrong fix without a lock | `EverybodyGoes` fails | 1,605 | 5 s |
| `LoginsLooksOnce.cfg` | wrong fix that waits once and doesn't look again | `LoginsApart` fails | 1,488 | 2 s |
| `LoginsMarksAtSendOnly.cfg` | wrong fix that only notes when it sends | `LoginsApart` fails | 1,688 | 3 s |
| `LoginsMarksInHookOnly.cfg` | wrong fix that only notes when the library's hook ends | `LoginsApart` fails | 4,095 | 2 s |
| `LimitLongHook.cfg` | known limit: the bot's own hook goes on for up to 6 s | `LoginsApart` fails | 5,261 | 4 s |

Callers log in again and again and can be cancelled at any moment, so a run has no end. `tests/test_login_spacing.py` checks
`LoginsApart` and `NoNeedlessWait` on the real hook with every pair and 2,000 random triples of calls.

**Known limits.**

- Many calls at once take long: 20 shards need about 110 seconds. An attempt is given up after 60 seconds, without a login, and the shard
  then tries again by itself. While the supervisor waits for its turn, other lost shards wait, too.
- Two programs, or two `Client` objects, with the same token know nothing of each other.
- Bots for which Discord allows several logins at once (`max_concurrency`) still get one in 5 seconds from the library's hook, as in
  the launch. They need a hook of their own.

## Assumptions that TLC doesn't check

- aiohttp 3.14 behaves as read in its source: `close()` wakes a task that is inside `receive()`. Closing the session cuts
  every transport.
- A presence that Discord has got lets its send return before the shard has another connection. Both happen within one round of the event loop, and a
  new connection takes at least a few trips over the network.
- A presence whose send returned without an error on the shard's present connection has reached Discord. See [Known limits](#known-limits).
- A failed `from_client()` leaves no socket open. The gateway fixes see to that.
- When `poll_event` raises, the socket is closed, unless a send failed. Both cases are modeled.
- In the model, the heartbeat closes every socket that nobody reads (`HeartbeatTimeout`). After a cancelled `disconnect()` that is
  wrong, because `disconnect()` stops the heartbeat first. It only concerns `CancelledDisconnect`, where `NoOrphans` fails before
  the heartbeat could act. With the fix, the socket is always closed.
- With the fixes, a worker reads on while the client closes. In the model it can also stop there after a message (`WorkerLoops`).
  Nothing forces that step, so TLC checks both.
- A socket that is being closed counts as closed at once.
- Without the fix for `QueueStarvation`, events of the same type are served in turn when at most three are waiting. Python's heap
  does that. With four or more it doesn't, which only a test shows.
- How long a pause is. The model only knows whether there is one. Tests check which kind of pause comes, and when they start over
  (`tests/test_reconnect_pauses.py`).
- The server in the tests is a local fake.

## Looked like bugs, but aren't

- **`disconnect()` on a shard that is down does nothing, and the shard comes back by itself.** That is documented: "If the
  shard is already disconnected this does nothing."
- **A leftover `clean_close` event after reopening.** If `connect()` ended because of a fatal error, the wake-up event of
  `close()` stays in the queue. It would end the next `connect()` at once. But logging in again always makes a new queue.
- **`connect()` raises `GatewayNotFound` if Discord can't be asked for the number of shards.** That is documented.
- **RECONNECT and INVALID_SESSION still reconnect with `reconnect=False`.** Only losses and timeouts count as failures.

## Known limits

These happen with the fixes. Unless it says otherwise, they happen without them, too.

- **With a dead resume URL, the pause before the default gateway can get long.** A session keeps its resume URL as long as it
  lives. If that address is dead, each reconnect first tries it once and pauses before it tries the default gateway. If the
  connections in between don't hold for [long enough](#connections-that-are-lost-too-soon), the longest possible pause doubles:
  2 s, 4 s, and so on up to 1024 s. After one that does, it starts at 2 s again. Without the fixes, the shard either repeats the dead address
  forever (`DeadResumeUrl`), or starts a new session, which gets a new resume URL (`SessionGivenUp`).
- **After one failed attempt at the resume URL, a shard tries only the default gateway** until it is logged in. If the default
  gateway is down for longer, the shard stays down that long, even if the resume URL works again. Without the fixes it tries
  the resume URL again in some of these cases.
- **A `disconnect()` or `reconnect()` can hide a fatal close code.** That needs a call on the shard in the same event loop round
  in which Discord's close frame arrives. The call ends the worker before it has read the code, so `connect()` doesn't raise
  for it. The library at `6a4a72e4` does the same.
- **Lost shards wait until every shard is launched**, and so does a fatal error. The supervisor starts after the launch.
  A call on a `ShardInfo` doesn't wait for that. It [gets its turn](#logins-close-together) between two launches.
- **`close()` while `start()` still logs in or asks for the number of shards** makes `start()` raise
  `aiohttp.ClientConnectionError: Connector is closed.` or `RuntimeError: Session is closed`. `Client` does the same during
  login.
- **`start()` can return long after `close()` if it connects or launches a shard itself.** An attempt that is in a
  `before_identify_hook` isn't cut off. It ends when the hook does, or with the timeout of the attempt: 60 s, or
  `shard_connect_timeout` during the launch. The hook of the library takes 5 s. `Client` does the same.
- **A `before_identify_hook` that connects its own shard** waits for a lock that its own attempt holds. The 60 s timeout of
  the attempt ends that, and the shard tries again after a pause. That was seen with a limit of 2 s. Without the fix for `ConcurrentConnects`, the hook calls itself until a
  `RecursionError` stops the bot.
- **A cleanup that waits for another task, which in turn awaits `client.close()`, hangs forever.** The gateway model has the
  same limit. So does one that waits for `start()` to return. Without the fixes that hangs too, unless `close()` comes while a
  shard is launched or reconnects.
- **If the resume host answers with a server error (5xx), the shard starts a new session** at the default gateway within the
  same attempt. `DiscordWebSocket.from_client` does that on purpose, for every client. If that login fails before READY, the next
  attempt resumes the old session.
- **`clear()` and `start()` without `close()`** leave two `connect()` loops and two connections per shard. `clear()` is
  documented to reopen a client, not to close it.
- **`change_presence()` without a `shard_id` stops at the first shard that is down**, and the shards after it aren't changed. It
  raises the error, and `guild.me` shows the new presence only for the shards before it.
- **`guild.me` can be wrong if the connection ends, or the caller is cancelled, while a presence is being sent.** Nobody tells the library then whether Discord got it.
  If aiohttp reports an error, or the call is cancelled, `guild.me` keeps the old presence. If aiohttp returns from the send without an error, it shows the new one.
- Discord drops changes of the presence beyond 5 in 20 seconds. The model takes each one as arrived, because the library
  [keeps to that limit](../gateway-limiter/README.md#changes-of-the-presence).

## Left out

- The [limit on sending](../gateway-limiter/README.md), which has a model of its own. Here a send takes any time.
- What happens inside one connection (the gateway client model), and READY and member chunking (`state.py`).
- Real time, except in [`LoginSpacing`](#logins-close-together). A pause is a state that ends some time later, so TLC can't tell 5 s from 1024 s.
- Python before 3.12, where `wait_for` runs `from_client` in a task of its own. Only the tests cover that, such as
  `tests/test_cancelled_waits.py`.
- A close code 4007 or 4009 before HELLO, which ends the session. Only a test covers it. The model has
  INVALID_SESSION after the connection is set up.
- The exact priority of `EventType.close`: the model treats it like `terminate`.
- `disconnect` events that an old shard dispatches to a reopened client. The fix for `OldShardSurvives` prevents them.
- More than one reopening.
- `clear()` on a client that nobody closed. It empties the cache, which the model doesn't have, so it would be a step that
  changes nothing. A test checks that the shards survive it.
