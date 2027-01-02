# Gateway client: connect, resume, reconnect, close

A TLA+ model of how one `discord.Client` without sharding keeps its connection to Discord. TLC, the TLA+ model
checker, tries every order in which the tasks, the heartbeat thread, Discord and the network can act.

The model finds 27 bugs in the library at commit `6a4a72e4`. Each was reproduced with the real library. With the fixes
described [below](#fixes), TLC finds no error within the limits listed under [Results](#results).

Three more, in what an old login or close does to a client that was reopened, came up [later](#found-later).

The library here has all of these fixes.

## How it works

- The **gateway** is a WebSocket. The client opens it, Discord says HELLO, and the client logs in. IDENTIFY starts a new
  session, answered by READY. RESUME continues an old session, answered by RESUMED.
- `Client.connect` is a loop. It opens a connection, reads events until something goes wrong, then opens the next one.
- READY names a **resume URL**. A RESUME goes there, an IDENTIFY goes to the default gateway.
- A **heartbeat thread**, one per connection, asks the event loop to send a heartbeat at a fixed interval.
- `Client.close` ends all of it. `Client.clear` makes a closed client usable again.

## What is modeled

| Part of the model | Code |
| --- | --- |
| `Dial`, `Connected`, `FallBack`, `Hello`, `HookEnds`, `AttemptTimesOut` | `DiscordWebSocket.from_client` under the 60 s `wait_for` |
| `Ready`, `Resumed`, `InvalidSession`, `LoginRefused`, `AskedToReconnect`, `ConnectionLost`, `SessionExpires`, `Notice`, `ShutEnds` | `poll_event`, `received_message` |
| `OnReconnect`, `OnError`, `NextPar`, `BackoffEnds`, `FatalClose`, `ClosingSeen` | the `except` branches of `Client.connect` |
| `UserCloses`, `CloseVoice`, `CleanupCallsClose`, `CloseSocketEnds`, `CloseEnds`, `CloseCallerCancelled` | `Client.close`, `HTTPClient.close` |
| `Clear`, `Login`, `SetupEnds` | `Client.clear`, `HTTPClient.clear`, `HTTPClient.static_login`, `Client.start` around `setup_hook` |
| `RequestEnds`, `RequestFails` | the two requests of `Client.login`: `HTTPClient.static_login` and `application_info` |
| `BotCloses`, `UnloadEnds` | `BotBase.close` in `ext/commands/bot.py`, which unloads the extensions and cogs first |
| `Thread...`, `Loop...` | `KeepAliveHandler.run` and what it schedules on the event loop |
| `HeartbeatRequested`, `LimiterOpens`, `ReplyFails` | the reply to a heartbeat request, through `GatewayRatelimiter` |

An action runs from one `await` that really suspends to the next. The heartbeat thread's steps can fall between any two
of them. The constant `Fixed` names the bugs that are treated as fixed: `{}` is the library at commit `6a4a72e4`, and all of
them is the library with the fixes. The constant `Reconnect` is the argument `reconnect` of `start()`.
The constant `Parts` switches on the requests of `login()` and the cleanup of a `commands.Bot`. Without them, logging in is one
step up to `setup_hook`, and the client has no cogs.

## Properties

| Property | In plain words |
| --- | --- |
| `NoCrash` | `connect()` never dies of an `AttributeError`. |
| `ResumeHasSession` | A RESUME always names a session. |
| `NewSessionAtDefault` | A new session starts at the default gateway, not at an old resume URL. |
| `ResumeUrlKept` | The client knows the resume URL of its session, wherever it is connected. |
| `FormatRequested` | Every connection asks for the API version, encoding and compression that the client decodes. |
| `FailuresArePaced` | After an attempt that didn't log in, there is a pause before the next one. |
| `CloseEndsBackoff` | When `close()` has returned, `connect()` isn't sleeping before another attempt. |
| `CloseCodeKept` | Discord receives the close code that was asked for first. |
| `NoOrphans` | A connection that nobody refers to any more is closed, and its thread was told to stop. |
| `ReaderNeverLimited` | Reading events never waits for the limit on sending. |
| `ReopenLogsIn` | After `close()` and `clear()`, `start()` can log in. |
| `HeartbeatHasLoop` | Every heartbeat thread has an event loop to send with. |
| `LoggedInMeansReady` | A client that is logged in has received READY since it was opened, so its cache is filled. |
| `OldLoopStops` | A `connect()` from before `clear()` opens no connection after it. |
| `OldLoopIsQuiet` | Nor does it dispatch events or call `close()` there. |
| `OldLoginIsQuiet` | A `login()` from before `clear()` writes nothing into the reopened client, and doesn't run its `setup_hook`. |
| `TokenKept` | A client that logs in or is logged in has the token of that `login()`. |
| `OldCloseIsQuiet` | A `Bot.close()` from before `clear()` doesn't close the reopened bot. |
| `OpenClientWorks` | A client that nobody closed keeps its HTTP session and event loop. |
| `ReconnectFalseHolds` | With `reconnect=False`, a lost connection isn't dialled again. |
| `CloseCalledOnce` | `connect()` doesn't call `close()` on a client that is already being closed. |
| `ReturnMeansClosed` | When `connect()` returns because the client was closed, the closing is over. |
| `FatalCodeEndsConnect` | A fatal close code from Discord ends `connect()`, also when the connection is already going down. |
| `FatalClosesClient` | When `connect()` raises for a fatal close code, the client is closed. |
| `Connects` (liveness) | The client gets logged in, unless it is closed or `connect()` ends. |
| `CloseCompletes` (liveness) | After `close()` is called, closing finishes, `connect()` returns and no socket stays open. |
| `CloseStopsConnect` (liveness) | The part of `CloseCompletes` that a user notices: after `close()` is called, `connect()` returns and no socket stays open. |
| `ThreadsEnd` (liveness) | When the event loop is gone, every heartbeat thread ends. |

Liveness needs fairness: an assumption about what surely happens in the end. The model assumes that ready tasks run, timers
run out, a before-identify hook returns, a closing handshake ends (aiohttp stops waiting after 30 s), and a working
Discord answers. It assumes nothing about when faults, `close()` or `clear()` happen. Faults are limited in number, so
`Connects` means: once things stop going wrong, the client gets logged in. A resume host that broke stays broken.

## Bugs

This is the library at commit `6a4a72e4`, and the line numbers are the ones there. "Severity" is about a bot in
production. Every bug has a config with its own name, which fixes all the others and fails with the property given here.
`repro` names the case in `repro/cases.py`. The tests of a bug are under its name in `tests/test_gateway_client.py`.

| Bug | What happens | Where | Trigger | Property | Severity | repro |
| --- | --- | --- | --- | --- | --- | --- |
| `DeadResumeUrl` | The client tries the same dead resume URL forever and never the default gateway. | `client.py:791`, `gateway.py:399` | The resume host refuses, hangs up, times out or answers 4xx. Only 5xx falls back. | `Connects` | high | `dead_resume_url` |
| `ResumeUrlForgotten` | Every later RESUME of the session goes to the default gateway. Discord documents that this leads to more disconnects. | `gateway.py:401`, `413` | The resume URL answers 5xx, and the fallback is dropped before READY. | `ResumeUrlKept` | medium | `resume_url_forgotten` |
| `BareFallbackUrl` | The fallback after a 5xx connects without version, encoding and compression, so nothing guarantees the format that the client decodes. Discord then compresses READY with zlib, which a client that decodes zstd can't read: `ZstdError`. See [Assumptions](#assumptions-that-tlc-doesnt-check). | `gateway.py:400` | The resume URL answers 5xx. | `FormatRequested` | high | `fallback_without_query` |
| `BackoffIgnoresClose` | `connect()` keeps sleeping after `close()`, for up to 1024 s, and the program doesn't exit. | `client.py:782` | `close()` during a pause between attempts. | `CloseEndsBackoff` | high | `close_during_backoff` |
| `CancelledClose` | Cancelling one caller of `close()` cancels the closing itself. The socket stays open, `connect()` goes on, `is_closed()` is true, and every later `close()` raises `CancelledError`. | `client.py:802`, `818`, `359` | `wait_for(client.close(), ...)` runs out, for example while voice disconnects. | `CloseStopsConnect` | high | `cancelled_close`, `cancelled_close_hits_other_callers` |
| `NoSocketYet` | `connect()` dies with `AttributeError: 'NoneType' object has no attribute 'sequence'`. | `client.py:735` | The very first connection is lost, or the client is closed, before HELLO. | `NoCrash` | high | `first_connection_dropped`, `close_while_waiting_for_hello` |
| `NoBackoff` | The client reconnects with no pause, as fast as the network allows. | `client.py:738`, `767` | Discord accepts connections but drops each one. | `FailuresArePaced` | medium | `reconnect_without_backoff` |
| `ResumeWithoutSession` | The client sends RESUME with `session_id: null`. Discord answers with INVALID_SESSION at once, so the client logs in after one lost attempt. If Discord closed the connection instead, the client would repeat the RESUME forever. | `client.py:735`, `788` | The connection is lost between IDENTIFY and READY, or the first attempt after INVALID_SESSION fails. | `ResumeHasSession` | low | `resume_without_session` |
| `RefusedSessionLoop` | The client repeats the same rejected RESUME forever. Discord documents both 4007 (invalid sequence) and 4009 (session timed out) as "reconnect and start a new session". Sharded clients do the same. | `gateway.py:678` | Discord answers RESUME with 4007 or 4009. | `Connects` | high | `invalid_seq_loop`, `expired_session_loop`, `expired_session_loop_sharded` |
| `DispatchAfterClose` | `connect()` dies with `AttributeError: '_MissingSentinel' object has no attribute 'create_task'`. | `client.py:526`, `815` | The client has `on_disconnect`, and `close()` is called during the 5 s pause before IDENTIFY. | `NoCrash` | medium | `dispatch_after_close` |
| `CloseCodeLost` | Discord receives 4000 instead of 1000, which leaves the session alive, so the bot can look online after it closed. | `gateway.py:670`, `256` | Any `close()` while the client is reading, which is almost always. | `CloseCodeKept` | medium | `close_code` |
| `HeartbeatReplyQueued` | The reader waits for the send limit before it answers a heartbeat request, and reads nothing meanwhile, for up to 60 s or longer if other messages queue. | `gateway.py:562` | Discord asks for a heartbeat after 110 sends within a minute. | `ReaderNeverLimited` | medium | `heartbeat_request_rate_limited` |
| `OrphanConnection` | An abandoned connection stays open and its thread keeps sending heartbeats, until the thread notices 60 s of silence or a failed send. | `gateway.py:430`, `client.py:740` | An attempt times out or is cancelled after HELLO, or a send fails inside `poll_event`. | `NoOrphans` | low | `orphan_connection`, `orphan_thread_after_close`, `orphan_after_failed_reply` |
| `CloseStepRaises` | Closing stops halfway: the socket stays open and `connect()` goes on, but `is_closed()` is true. | `client.py:805` | A `Translator.unload` raises. | `CloseStopsConnect` | low | `close_step_raises` |
| `IdentifyAtResumeUrl` | A new session starts at the old resume URL. | `client.py:736` | INVALID_SESSION after a resume. | `NewSessionAtDefault` | low | `identify_at_resume_url` |
| `ThreadOutlivesLoop` | The heartbeat thread waits forever for an event loop that is closed, and logs a warning every 10 s. | `gateway.py:182`, `165` | The loop closes in the moment after the thread scheduled a heartbeat. | `ThreadsEnd` | low | `heartbeat_thread_outlives_loop` |
| `ReopenClosedConnector` | `start()` after `close()` and `clear()` raises `RuntimeError: Session is closed`, though `clear()` is documented to reopen the client. | `http.py:552`, `831` | Every reopening. | `ReopenLogsIn` | medium | `reopen` |
| `ReopenWithoutLoop` | The reopened client's heartbeat thread dies at once, so Discord drops the connection again and again. | `client.py:820`, `672` | Reopening with `start()` and without `async with`. Hidden by `ReopenClosedConnector`. | `HeartbeatHasLoop` | medium | `reopen_without_loop` |
| `ReopenResumesOldSession` | The reopened client resumes the session from before. No READY comes, so the cache stays empty and `wait_until_ready()` never returns. | `client.py:820` | The first connection after reopening fails while Discord still has the old session. Hidden by `ReopenClosedConnector`. | `LoggedInMeansReady` | low | `reopen_resumes_old_session` |
| `OldLoopSurvivesClear` | Two `connect()` loops run for one client. | `client.py:827`, `725`, `853` | `close()`, `clear()` and `start()` while the old `start()` is still in a hook or an attempt. Hidden by `ReopenClosedConnector`. | `OldLoopStops` | low | `old_loop_survives_clear`, `setup_hook_outlives_clear`, `login_outlives_clear` |
| `OldLoopDisturbsNew` | The old loop dispatches `disconnect` to the reopened client, and with `reconnect=False` closes it. | `client.py:734`, `747` | As above, with the old `before_identify_hook` suspended. | `OldLoopIsQuiet` | low | `identify_hook_outlives_clear`, `identify_hook_outlives_clear_without_reconnect` |
| `ClearDuringClose` | The old closing goes on in the reopened client: it closes the new HTTP session and connection and takes the event loop away, while `is_closed()` is false. | `client.py:827`, `805` | `clear()` before the closing is over. That is the normal case after `start()` returns, see `ReturnsWhileClosing`. | `OpenClientWorks` | medium | `clear_while_closing`, `clear_after_close_timed_out` |
| `ReturnsWhileClosing` | `connect()` and `start()` return while the closing still runs, so the plain loop `await client.start(); client.clear()` breaks the client that it reopens. | `client.py:725`, `755` | Any `close()` from another task, for example a command or an event handler. | `ReturnMeansClosed` | medium | `restart_loop` |
| `CloseCodeOverwritten` | The client reads the close code after closing the socket itself. aiohttp has replaced it with 1006 by then, so the client reconnects after a fatal code such as 4004, and resumes after 4009. | `gateway.py:670`, `675` | The connection is already going down when the client reads Discord's close frame. | `FatalCodeEndsConnect` | medium | `close_code_overwritten`, `expired_session_code_overwritten` |
| `ReconnectFalseIgnored` | `connect(reconnect=False)` reconnects anyway, though it is documented to cover internet failure. Sharded clients do the same. | `client.py:732`, `shard.py:171`, `205` | The network is lost, Discord closes the connection, or it is silent for 60 s. | `ReconnectFalseHolds` | medium | `reconnect_false_after_loss`, `reconnect_false_after_loss_sharded` |
| `CloseCalledTwice` | `connect()` calls the bot's own `close()` again after the bot closed itself. | `client.py:748` | `reconnect=False` and an overridden `close()`. | `CloseCalledOnce` | low | `close_called_twice` |
| `PrivilegedLeavesOpen` | `PrivilegedIntentsRequired` is raised with the client and its HTTP session still open. Other fatal codes close both. | `client.py:775` | Close code 4014, and `start()` without `async with`. | `FatalClosesClient` | low | `privileged_intents_leave_client_open` |

Without the fix for `ResumeUrlForgotten`, the one for `DeadResumeUrl` would make it common: after each failed attempt, the
next one goes to the default gateway.

`CloseWaitsForItself` isn't in this table because the library at that commit doesn't have it. The `asyncio.shield` that fixes
`CancelledClose` would add it: a cleanup such as `Translator.unload` that awaits `client.close()` would make the closing
wait for itself forever. Without the shield that is a `RuntimeError` that leaves the socket open, one way to get
`CloseStepRaises` (`cleanup_calls_close`). It has a config, a fix and tests like the others.

### Found later

These need a client that is closed, cleared and started again while an old call still waits. They have configs and tests like
the others, and no case in `repro`. `tests/test_gateway_client.py` shows each one in the real library.

| Bug | What happens | Where | Trigger | Property | Severity |
| --- | --- | --- | --- | --- | --- |
| `OldLoginGoesOn` | The old `login()` goes on in the reopened client. It writes `user` and `application` there and runs `setup_hook`, so that runs twice: a bot loads its extensions and syncs its commands again. | `Client.login` | The old login repeats a request, after an error 500 or a rate limit. The library sleeps before it repeats one, and then uses the new HTTP session. | `OldLoginIsQuiet` | low |
| `OldLoginTakesToken` | The reopened client has no token any more, so each of its requests fails with 401. | `HTTPClient.static_login` | As above, and the old login fails in the end. It puts back the token from before itself, which is `None`. | `TokenKept` | low |
| `OldCloseGoesOn` | The reopened bot loses cogs, and is closed. | `BotBase.close` | A `cog_unload` or an extension's `teardown` takes long, and something else closes the bot meanwhile. The second `close()` finds nothing left to unload, so it ends first. | `OldCloseIsQuiet` | low |

## Fixes

The model's `Fix(...)` branches describe exactly these.

| Bug | Fix |
| --- | --- |
| `DeadResumeUrl` | If an attempt ended without READY or RESUMED, the next one goes to the default gateway, still as a RESUME. Once an attempt has logged in, the resume URL is used again. |
| `ResumeUrlForgotten` | `connect()` hands the session's resume URL to `from_client` with every attempt, and it stays in `ws.gateway` wherever that attempt goes. Only READY names a new one. |
| `BareFallbackUrl` | Build the fallback URL with the same query. |
| `BackoffIgnoresClose` | Wait for "closing has started" with the delay as timeout, instead of sleeping. |
| `CancelledClose` | Await the closing task through `asyncio.shield`, in `close()` and `__aexit__`. This needs `CloseWaitsForItself` below. |
| `NoSocketYet` | Leave `ws_params` alone if `self.ws` is None, as the other branch does. |
| `NoBackoff` | In the `ReconnectWebSocket` and connection-reset branches, back off if the attempt ended without READY or RESUMED. If Discord refuses a RESUME, the pause is 1 to 5 s instead, because Discord is there. The backoff would still be at the level of the outage before, up to 1024 s. |
| `ResumeWithoutSession` | IDENTIFY if there is no session ID. |
| `RefusedSessionLoop` | On 4007 and 4009, forget the session and raise `ReconnectWebSocket(resume=False)`. `poll_event` is shared, so `shard.py` needs no change for this. |
| `DispatchAfterClose` | Schedule the handler through `ConnectionState.loop`, which `close()` leaves alone. `asyncio.create_task` would be wrong: `dispatch()` may be called from another thread. |
| `CloseCodeLost` | `DiscordClientWebSocketResponse.close` remembers the first code and always sends that. A change in `poll_event` alone isn't enough: aiohttp's `receive()` can also be the one that closes. |
| `HeartbeatReplyQueued` | Answer with `send_heartbeat`, which skips the limit, as the thread does. With `enable_debug_events`, `socket_raw_send` is still dispatched for the answer. |
| `OrphanConnection` | Close the socket if `from_client` fails after opening it, and in `connect()`'s error branch. `from_client` sends the close frame and doesn't wait for the answer, because the failure may be a cancellation. |
| `CloseStepRaises` | Put each later step of `_close` in a `finally`. It also runs if the closing itself is cancelled, as at the end of `asyncio.run()`. |
| `IdentifyAtResumeUrl` | Forget the resume URL together with the session, and use it only after an attempt that logged in. |
| `ThreadOutlivesLoop` | When waiting times out, stop if the loop is closed. |
| `ReopenClosedConnector` | `HTTPClient.clear` also forgets the closed connector, if the library made it. With a closed connector from the user, logging in raises a `RuntimeError` that says to set a new one. |
| `ReopenWithoutLoop` | `login()` sets up the asyncio objects once per opening, not once per client. `clear()` gives the client the loop that its state still has, so `wait_for()` works before `start()`, too. The model doesn't have this line. |
| `ReopenResumesOldSession` | `Client.clear` sets `self.ws` to None. |
| `OldLoopSurvivesClear` | One "closing has started" token per opening. `clear()` makes a new one. `connect()` keeps the one it began with, and `login()` raises `ClientException` if the token has changed by the time `setup_hook` returns. |
| `OldLoginGoesOn` | `login()` compares the token after each request, too, before it uses the reply. |
| `OldLoginTakesToken` | `static_login` puts the old token back only if the HTTP session is still the one that it made. |
| `OldCloseGoesOn` | `BotBase.close()` keeps the token that it began with. Once the client has another one, it stops. |
| `OldLoopDisturbsNew` | `connect()` returns quietly if its token isn't the client's current one. |
| `ClearDuringClose` | `clear()` raises `ClientException` while the closing runs, and changes nothing. |
| `ReturnsWhileClosing` | `connect()` waits for the closing task before it returns. Cancelling `connect()` ends the wait at once, and an error in the closing goes to the caller of `close()`. A closing that is already over isn't waited for, because its task may belong to an event loop that is closed. |
| `CloseCodeOverwritten` | Read the close code, and decide what to do about it, before closing the socket. Upstream has the same fix, see [below](#the-upstream-fix). |
| `ReconnectFalseIgnored` | `poll_event` attaches a `ConnectionClosed` to `ReconnectWebSocket` when the connection was lost. With `reconnect=False`, `connect()` closes the client and raises that. The same in `Shard`. |
| `CloseCalledTwice` | Check whether the client is being closed before `reconnect`. |
| `PrivilegedLeavesOpen` | Close the client first, then raise. |
| `CloseWaitsForItself` | `close()` returns at once if the closing task itself calls it. |

**Why `clear()` raises.** A closing that only touches the socket, HTTP session and token of its own opening isn't enough.
Before that, it disconnects voice and unloads the translator, and those belong to the `ConnectionState` that both openings
share. A late `VoiceClient.cleanup` removes the reopened client's new voice client of the same guild, and a late `unload`
hits its new translator.

## The library with the fixes

`tests/test_gateway_client.py` runs real clients against a fake Discord on 127.0.0.1 (`tests/fakes`).
Each bug has at least one test that fails without its fix. One more test takes a client through its whole life: connect,
resume, start a new session, close, `clear()` and start again.

### Behavior that differs from `6a4a72e4`

The fixes leave these as they were:

- `dispatch()` from another thread, also one with its own event loop, runs the handler in the client's loop
  (`dispatch_from_thread`, `dispatch_from_other_loop`).
- `clear()` on a client that was never closed only empties the cache. The connection goes on (`clear_while_connected`).
- A connector from the user is never replaced (`own_connector_after_reopening`).
- `close()` may be called anywhere: in `setup_hook`, in `before_identify_hook`, in an event handler, in an overridden
  `close()` or in another task. `start()` returns each time (`close_from_everywhere`).
- The events, log messages, logins and close codes are the same after RECONNECT, INVALID_SESSION, close codes 1000 and
  4000, a lost network, silence and a heartbeat request, with and without sharding.

For a client that stays open, these are different:

- After 4007 and 4009 the client starts a new session, so READY comes instead of RESUMED.
- After an attempt that didn't log in there is a pause (up to 2 s at first), and the next attempt goes to the default
  gateway. After a refused RESUME the pause is 1 to 5 s.
- There is also a pause after the second connection in a row that logged in but was lost too soon. The pauses start over after
  one that held for long enough: 86.4 s after a login, and after a RESUME as long as the longest possible pause so far, up to
  the same 86.4 s (`GatewayBackoff`, `tests/test_reconnect_pauses.py`).
- An attempt that is cancelled or times out after the connection opened now closes that connection. It sends the close
  frame and doesn't wait for the answer (`cancelled_attempt_with_silent_server`).
- With `reconnect=False`, a lost connection ends `connect()`.

And for a client that is closed or reopened:

- `start()` returns once the client is closed, not some moments earlier.
- A `login()` from before `clear()` raises `ClientException` when its next reply from Discord comes, and not only after its
  `setup_hook`.
- `clear()` raises while the client is closing. That includes a `clear()` in `on_disconnect` when the client shuts down: the
  error goes to `on_error`, and the rest of the handler doesn't run.
- A `wait_until_ready()` from before `close()` returns when the client is reopened in the same event loop and gets ready
  (`waiter_from_before_close`). It used to wait forever if the client was entered with `async with` again.

### Sharded clients

`AutoShardedClient` has its own `connect()` and `close()`, so the fixes in those two methods don't reach it. Its own fixes are
those of the [shard supervisor model](../shard-supervisor/README.md).

`AutoShardedClient` inherits these from `Client`, with their changes:

| Inherited | With sharding |
| --- | --- |
| `clear()` | Raises while closing. If the client was closed, it forgets the shards. It leaves the event loop and the queue of the shards alone, so a `close()` after it works (`sharded_close_after_clear`, `sharded_restart_loop`). |
| `login()` | Makes a new shard queue for each opening. After a cancelled `start()`, the "clean close" item in the old queue used to end the next `start()` at once (`sharded_restart_after_cancelled_start`). |
| `dispatch()` | Works between `clear()` and `start()`, as before (`sharded_dispatch_after_clear`). |
| `async with` | Cancelling its end doesn't cancel the closing. |

The fixes in `gateway.py` and `http.py`, and `reconnect=False`, cover sharded clients too.

### The upstream fix

Upstream's commit `5ebf4e59` fixes `CloseCodeOverwritten` with the same lines in `poll_event`. The fixes here add two
things around them that upstream doesn't have: 4007 and 4009 start a new session, and the exception says whether the
connection was lost. Upstream's fix alone still resumes after 4009.

## Results

Run from this directory, with `tla2tools.jar` from the TLA+ tools in it:

```
java -cp tla2tools.jar tlc2.TLC -config GatewayClient.cfg -lncheck final GatewayClient.tla
java -cp tla2tools.jar tlc2.TLC -config AsWritten.cfg -lncheck final GatewayClient.tla
java -cp tla2tools.jar tlc2.TLC -config DeadResumeUrl.cfg -lncheck final GatewayClient.tla   (and so on for each bug)
python run_all.py "java -cp tla2tools.jar tlc2.TLC -workers 4" [config names]
python repro/run.py            (looks for each bug in the installed library)
python repro/limits.py         (the known limits)
```

`run_all.py` runs all configs, or the named ones, and compares each result with the expected one. `repro/run.py` prints
`BUG`, `ok` or `ERR` for each case. `ERR` means that the case didn't get to the moment where the bug can happen, or ended in
a way that is neither the bug nor the correct behavior. The exit code is 0 only if every case is `ok`.

| Config | What is fixed | Result | Distinct states | Time |
| --- | --- | --- | --- | --- |
| `GatewayClient.cfg` | all fixed, one opening, 2 faults | no error | 21,393 (all) | 1 min 35 s |
| `NoReconnect.cfg` | the same with `reconnect=False` | no error | 15,564 (all) | 1 min 30 s |
| `MoreFaults.cfg` | all fixed, one opening, 3 faults, 4 sockets | no error | 270,127 (all) | 34 min 8 s |
| `LoginsSafety.cfg` | all fixed, with the parts `login` and `bot`, close, clear and start again, 2 faults, safety only | no error | 2,894,634 (all) | 4 min 30 s |
| `Logins.cfg` | the same with 1 fault, and liveness | no error | 260,776 (all) | 9 min 58 s |
| `Reopen.cfg` | all fixed, close, clear and start again, 2 faults | no error | 904,770 (all) | 2 h 12 min |
| `ReopenNoReconnect.cfg` | the same with `reconnect=False` | no error | 753,264 (all) | 1 h 58 min |
| `AsWritten.cfg` | nothing fixed | `ReturnMeansClosed` fails | 42 | 6 s |
| `Coverage.cfg` | nothing fixed but `ReopenClosedConnector` and `ClearDuringClose`, checks only `TypeOK` | no error | 28,739,874 (all) | 2 h 2 min |
| `DeadResumeUrl.cfg` | all but this one | `Connects` fails | 23,193 | 39 s |
| `ResumeUrlForgotten.cfg` | all but this one | `ResumeUrlKept` fails | 2,308 | 6 s |
| `BareFallbackUrl.cfg` | all but this one | `FormatRequested` fails | 1,752 | 12 s |
| `BackoffIgnoresClose.cfg` | all but this one | `CloseEndsBackoff` fails | 208 | 6 s |
| `CancelledClose.cfg` | all but this one | `CloseStopsConnect` fails | 22,799 | 33 s |
| `NoSocketYet.cfg` | all but this one | `NoCrash` fails | 183 | 6 s |
| `RefusedSessionLoop.cfg` | all but this one | `Connects` fails | 154,215 | 5 min 2 s |
| `NoBackoff.cfg` | all but this one | `FailuresArePaced` fails | 324 | 11 s |
| `ResumeWithoutSession.cfg` | all but this one | `ResumeHasSession` fails | 1,282 | 7 s |
| `DispatchAfterClose.cfg` | all but this one | `NoCrash` fails | 322 | 6 s |
| `CloseCodeLost.cfg` | all but this one | `CloseCodeKept` fails | 442 | 9 s |
| `CloseCodeOverwritten.cfg` | all but this one | `FatalCodeEndsConnect` fails | 174 | 10 s |
| `HeartbeatReplyQueued.cfg` | all but this one | `ReaderNeverLimited` fails | 137 | 10 s |
| `ReconnectFalseIgnored.cfg` | all but this one, `reconnect=False` | `ReconnectFalseHolds` fails | 117 | 6 s |
| `OrphanConnection.cfg` | all but this one | `NoOrphans` fails | 86 | 9 s |
| `CloseStepRaises.cfg` | all but this one | `CloseStopsConnect` fails | 21,673 | 35 s |
| `IdentifyAtResumeUrl.cfg` | all but this one | `NewSessionAtDefault` fails | 3,348 | 7 s |
| `ThreadOutlivesLoop.cfg` | all but this one | `ThreadsEnd` fails | 21,393 | 22 s |
| `CloseCalledTwice.cfg` | all but this one, `reconnect=False` | `CloseCalledOnce` fails | 121 | 10 s |
| `PrivilegedLeavesOpen.cfg` | all but this one | `FatalClosesClient` fails | 162 | 6 s |
| `CloseWaitsForItself.cfg` | all but this one | `CloseCompletes` fails | 21,635 | 49 s |
| `ReturnsWhileClosing.cfg` | all but this one | `ReturnMeansClosed` fails | 38 | 11 s |
| `ReopenClosedConnector.cfg` | all but this one, with reopening | `ReopenLogsIn` fails | 76 | 11 s |
| `ReopenWithoutLoop.cfg` | all but this one, with reopening | `HeartbeatHasLoop` fails | 963 | 14 s |
| `ReopenResumesOldSession.cfg` | all but this one, with reopening | `LoggedInMeansReady` fails | 41,502 | 20 s |
| `OldLoopSurvivesClear.cfg` | all but this one, with reopening | `OldLoopStops` fails | 203 | 6 s |
| `OldLoopDisturbsNew.cfg` | all but this one, with reopening | `OldLoopIsQuiet` fails | 863 | 11 s |
| `ClearDuringClose.cfg` | all but this one, with reopening | `OpenClientWorks` fails | 141 | 6 s |
| `OldLoginGoesOn.cfg` | all but this one, with reopening and both parts | `OldLoginIsQuiet` fails | 398 | 8 s |
| `OldLoginTakesToken.cfg` | all but this one, with reopening and both parts | `TokenKept` fails | 650 | 9 s |
| `OldCloseGoesOn.cfg` | all but this one, with reopening and both parts | `OldCloseIsQuiet` fails | 280 | 7 s |

"(all)" means that TLC visited every state the model can reach. A run that breaks an invariant stops there, so its number of
states varies a little between runs. Liveness is checked at the end. The times are with four workers on a busy PC.

**Every action is taken.** `Coverage.cfg` takes all of them except `ThreadGivesUp` and `ClosingSeen`, which only exist as
fixes and are taken in `GatewayClient.cfg`, and the four of `Parts`, which are taken in `LoginsSafety.cfg`. It counts states that differ only in the model's records of what happened as
one. With everything fixed, `SeesDead` and `LimiterOpens` can't happen: they are parts of `OldLoopSurvivesClear` and
`HeartbeatReplyQueued`.

**Every property can fail.** Each one except `TypeOK` is the one that some bug config breaks.

**Bounds.**

- *Faults.* Every bug shows with at most two. Three find nothing new, neither in the invariants nor in liveness.
- *Openings.* Two, because the bugs in reopening are about what the first one leaves behind.
- *Sockets.* Three `DiscordWebSocket` objects at once: `Client.ws`, the one being opened, and an old one whose thread is
  about to end. If another were needed, the model waits for that thread first. Four are allowed in `MoreFaults.cfg`, and find
  nothing new. With reopening, only three were tried.

**Python versions.** All tests in `tests/` pass on Python 3.10, 3.11, 3.12, 3.13 and 3.14 with aiohttp 3.14.5, on Windows.
There `repro/run.py` also finds none of the bugs in any of its 55 cases. Against the library at commit `6a4a72e4` it finds
them and exits with 1. A case that doesn't end within 90 s is reported as an error.

## Assumptions that TLC doesn't check

- aiohttp 3.14 behaves as read in its source: `close()` wakes a task that is inside `receive()`, and that task sends the
  close frame. Closing the session closes every transport.
- Discord behaves as documented: close codes 1000 and 1001 end a session, and 4007 and 4009 ask for a new one.
- The model and `repro/` let Discord close the connection with 4002 after a RESUME without a session ID. The real Discord
  [answers with INVALID_SESSION at once](https://github.com/zacker150/discord.py/blob/master/specs/discord-behaviour.md#4-a-wrong-resume-gives-invalid_session-not-a-close-code).
  So the endless repetition in `ResumeWithoutSession` doesn't happen there, but the RESUME with a null session ID does.
- After an IDENTIFY with `compress: true`, Discord compresses READY and GUILD_CREATE with zlib if the URL asked for no
  transport compression. That was [measured](../discord-behaviour.md#close-codes-and-payloads). The `ZstdError` crash in
  `BareFallbackUrl` depends on it, the missing query string doesn't.
- The server in the reproductions is a local fake. No real Discord was contacted.
- Sending HELLO's heartbeat, IDENTIFY and RESUME doesn't suspend. It would only if 64 KiB were waiting to be written.

## Looked like bugs, but aren't

- **`_close` and a connection that is being opened.** `self.ws` is still the old socket then. The new one is closed anyway,
  because closing the aiohttp session closes its transport before anything else can run.
- **`on_disconnect` when `close()` is called while reading.** The same `AttributeError` as in `DispatchAfterClose` was
  expected. With aiohttp 3.14 `connect()` finishes first, so it doesn't happen
  (`dispatch_after_close_while_polling`). The model allows both orders.
- **The thread and the reader both close the socket.** The second close does nothing.
- **After a 503 fallback, an IDENTIFY that is dropped before READY is followed by a RESUME of the old session**
  (`fallback_dropped_before_ready`). This is deliberate: the client always tries the session it has first, and Discord
  invalidates the session if it is gone.
- **`connect(reconnect=False)` still reconnects when Discord asks for it** with RECONNECT or INVALID_SESSION
  (`reconnect_false_follows_discord`). Only losses and timeouts count as failures. The documentation of `connect()` says so.

## Known limits

These happen with and without the fixes. `repro/limits.py` shows those without a case name.

- **`start()` can raise a bare `AssertionError`** from aiohttp if `close()` closes the HTTP session in the moment when the
  WebSocket handshake has just completed. The client is closed all the same.
- **`clear()` and `start()` without `close()`** leave two `connect()` loops and two connections. `clear()` is documented to
  reopen a client, not to close it.
- **A cleanup that waits for another task, which in turn awaits `client.close()`, hangs forever.**
  Only a direct call from the closing task can be told apart. A cleanup that waits for `start()` itself hangs too, because
  `start()` waits for the closing. Without the fixes that hangs only while the client is connected.
- **An overridden `close()` can still run twice** if the connection is lost with `reconnect=False` while the override does
  its own work, before it calls `super().close()`. Until then the library can't know that the client is closing.
- **`async with client:` from before `clear()` closes the reopened client** when its block ends. Leaving the block closes the
  client, whatever happened inside.
- **`login()` on a client that is closed but not cleared** logs in all the same and runs `setup_hook`. Nobody closes the HTTP
  session that it opens.
- With `reconnect=False`, close code 4014 raises `ConnectionClosed`, not `PrivilegedIntentsRequired`, as before.

## Left out

- The [limit on sending](../gateway-limiter/README.md), which has a model of its own.
- Sharding (`shard.py`), READY and member chunking (`state.py`), and voice. `_ready` is set at READY here.
- Real time. A pause is a state that ends some time later, so TLC can't tell 5 s from 1024 s.
- Python before 3.12, where `wait_for` runs `from_client` in a task of its own. The tests cover it: `connect()` hears of the
  end of an attempt a moment later, so `clear()` can come first. A cancellation can come first, too
  (`tests/test_cancelled_waits.py`).
- More than one reopening, and a `clear()` without `close()`.
- Threads that call `dispatch()`, and connectors from the user. The cases in `repro/` cover those.
