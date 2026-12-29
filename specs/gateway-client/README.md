# Gateway client: connect, resume, reconnect, close

A TLA+ model of how one `discord.Client` without sharding keeps its connection to Discord. TLC, the TLA+ model
checker, tries every order in which the tasks, the heartbeat thread, Discord and the network can act.

The code has 19 bugs that the model finds and that also happen in the real library. With all of them fixed, TLC finds no
error within the limits listed under [Results](#results).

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
| `Ready`, `Resumed`, `InvalidSession`, `AskedToReconnect`, `ConnectionLost`, `Notice`, `ShutEnds` | `poll_event`, `received_message` |
| `OnReconnect`, `OnError`, `NextPar`, `BackoffEnds`, `FatalClose` | the `except` branches of `Client.connect` |
| `UserCloses`, `CloseVoice`, `CloseSocketEnds`, `CloseEnds`, `CloseCallerCancelled` | `Client.close`, `HTTPClient.close` |
| `Clear`, `Login` | `Client.clear`, `HTTPClient.clear`, `HTTPClient.static_login` |
| `Thread...`, `Loop...` | `KeepAliveHandler.run` and what it schedules on the event loop |
| `HeartbeatRequested`, `LimiterOpens`, `ReplyFails` | the reply to a heartbeat request, through `GatewayRatelimiter` |

An action runs from one `await` that really suspends to the next. The heartbeat thread's steps can fall between any two
of them. The constant `Fixed` names the bugs that are treated as fixed, so the same model describes the current code
(`{}`) and the proposed one (all 19).

## Properties

| Property | In plain words |
| --- | --- |
| `NoCrash` | `connect()` never dies of an `AttributeError`. |
| `ResumeHasSession` | A RESUME always names a session. |
| `NewSessionAtDefault` | A new session starts at the default gateway, not at an old resume URL. |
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
| `Connects` (liveness) | The client gets logged in, unless it is closed or `connect()` ends. |
| `CloseCompletes` (liveness) | After `close()` is called, closing finishes, `connect()` returns and no socket stays open. |
| `CloseStopsConnect` (liveness) | The part of `CloseCompletes` that a user notices: after `close()` is called, `connect()` returns and no socket stays open. |
| `ThreadsEnd` (liveness) | When the event loop is gone, every heartbeat thread ends. |

Liveness needs fairness: an assumption about what surely happens in the end. The model assumes that ready tasks run, timers
run out, a before-identify hook returns, a closing handshake ends (aiohttp stops waiting after 30 s), and a working
Discord answers. It assumes nothing about when faults, `close()` or `clear()` happen. Faults are limited in number, so
`Connects` means: once things stop going wrong, the client gets logged in. A resume host that broke stays broken.

## Bugs

"Severity" is about a bot in production. Every bug has a config with its own name, which fixes all the others and fails with
the property given here. `repro` names the case in `repro/cases.py`.

| Bug | What happens | Where | Trigger | Property | Severity | repro |
| --- | --- | --- | --- | --- | --- | --- |
| `DeadResumeUrl` | The client tries the same dead resume URL forever and never the default gateway. | `client.py:791`, `gateway.py:399` | The resume host refuses, hangs up, times out or answers 4xx. Only 5xx falls back. | `Connects` | high | `dead_resume_url` |
| `BareFallbackUrl` | The fallback after a 5xx connects without version, encoding and compression. If Discord then compresses a payload, `connect()` dies with `ZstdError`. | `gateway.py:400` | The resume URL answers 5xx. | `FormatRequested` | high | `fallback_without_query` |
| `BackoffIgnoresClose` | `connect()` keeps sleeping after `close()`, for up to 1024 s, and the program doesn't exit. | `client.py:782` | `close()` during a pause between attempts. | `CloseEndsBackoff` | high | `close_during_backoff` |
| `CancelledClose` | Cancelling one caller of `close()` cancels the closing itself. The socket stays open, `connect()` goes on, `is_closed()` is true, and every later `close()` raises `CancelledError`. | `client.py:802`, `818`, `359` | `wait_for(client.close(), ...)` runs out, for example while voice disconnects. | `CloseStopsConnect` | high | `cancelled_close`, `cancelled_close_hits_other_callers` |
| `NoSocketYet` | `connect()` dies with `AttributeError: 'NoneType' object has no attribute 'sequence'`. | `client.py:735` | The very first connection is lost, or the client is closed, before HELLO. | `NoCrash` | high | `first_connection_dropped`, `close_while_waiting_for_hello` |
| `NoBackoff` | The client reconnects with no pause, as fast as the network allows. | `client.py:738`, `767` | Discord accepts connections but drops each one. | `FailuresArePaced` | medium | `reconnect_without_backoff` |
| `ResumeWithoutSession` | The client sends RESUME with `session_id: null`. If Discord answers with 4002, it does so forever. | `client.py:735`, `788` | The connection is lost between IDENTIFY and READY, or the first attempt after INVALID_SESSION fails. | `ResumeHasSession` | medium | `resume_without_session` |
| `InvalidSeqLoop` | The client repeats the same rejected RESUME forever. Discord documents 4007 as "reconnect and start a new session". | `gateway.py:678` | Discord closes with 4007. | `Connects` | medium | `invalid_seq_loop` |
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
| `OldLoopSurvivesClear` | Two `connect()` loops run for one client. | `client.py:827`, `725` | `clear()` before the old `connect()` has returned. Hidden by `ReopenClosedConnector`. | `OldLoopStops` | low | `old_loop_survives_clear` |

### Smallest fixes

The model's `Fix(...)` branches describe exactly these.

| Bug | Fix |
| --- | --- |
| `DeadResumeUrl` | If an attempt ended without READY or RESUMED, the next one goes to the default gateway, still as a RESUME. |
| `BareFallbackUrl` | Build the fallback URL with the same query. |
| `BackoffIgnoresClose` | Wait for "closing has started" with the delay as timeout, instead of sleeping. |
| `CancelledClose` | Await the closing task through `asyncio.shield`, in `close()` and `__aexit__`. |
| `NoSocketYet` | Leave `ws_params` alone if `self.ws` is None, as the other branch does. |
| `NoBackoff` | In the `ReconnectWebSocket` and connection-reset branches, back off if the attempt ended without READY or RESUMED. |
| `ResumeWithoutSession` | IDENTIFY if there is no session ID. |
| `InvalidSeqLoop` | On 4007, forget the session and raise `ReconnectWebSocket(resume=False)`. |
| `DispatchAfterClose` | Schedule event handlers with `asyncio.create_task`, not `self.loop`. |
| `CloseCodeLost` | `DiscordClientWebSocketResponse.close` remembers the first code and always sends that. A change in `poll_event` alone isn't enough: aiohttp's `receive()` can also be the one that closes. |
| `HeartbeatReplyQueued` | Answer with `send_heartbeat`, which skips the limit, as the thread does. |
| `OrphanConnection` | Close the socket if `from_client` fails after opening it, and in `connect()`'s error branch. |
| `CloseStepRaises` | Put the rest of `_close` in a `finally`. |
| `IdentifyAtResumeUrl` | Reset `gateway` when the next login is an IDENTIFY. |
| `ThreadOutlivesLoop` | When waiting times out, stop if the loop is closed. |
| `ReopenClosedConnector` | `HTTPClient.clear` also forgets the closed connector. |
| `ReopenWithoutLoop` | `Client.clear` sets `self.loop` back to its initial value. |
| `ReopenResumesOldSession` | `Client.clear` sets `self.ws` to None. |
| `OldLoopSurvivesClear` | `connect()` keeps the "closing has started" object it began with, and `clear()` makes a new one. |

`repro/proposed_fixes.patch` has all of them as one change to the library, to show that they work together. It isn't applied.

## Results

Run from this directory, one after another (`tlc.py` is a wrapper that starts `tla2tools.jar` with two workers):

```
python tlc.py -config GatewayClient.cfg -coverage 1 -lncheck final GatewayClient.tla
python tlc.py -config AsWritten.cfg GatewayClient.tla
python tlc.py -config DeadResumeUrl.cfg GatewayClient.tla      (and so on for each bug)
python repro/run.py                                            (every bug against the installed library, about 30 s)
```

| Config | What is fixed | Result | Distinct states | Time |
| --- | --- | --- | --- | --- |
| `GatewayClient.cfg` | all fixed, one opening, 2 faults | no error | 20,070 (all) | 37 s |
| `MoreFaults.cfg` | all fixed, one opening, 3 faults, invariants only | no error | 157,411 (all) | 18 s |
| `Reopen.cfg` | all fixed, close, clear and start again, 2 faults | no error | 651,713 (all) | 23 min 37 s |
| `AsWritten.cfg` | nothing fixed | `NoCrash` fails | 29 | 2 s |
| `Coverage.cfg` | nothing fixed but `ReopenClosedConnector`, checks only `TypeOK` | no error | 4,786,194 (all) | 6 min |
| `DeadResumeUrl.cfg` | all fixed but this one | `Connects` fails | 5,967 | 5 s |
| `BareFallbackUrl.cfg` | same | `FormatRequested` fails | 1,393 | 2 s |
| `BackoffIgnoresClose.cfg` | same | `CloseEndsBackoff` fails | 81 | 2 s |
| `CancelledClose.cfg` | same | `CloseStopsConnect` fails | 6,303 | 5 s |
| `NoSocketYet.cfg` | same | `NoCrash` fails | 63 | 2 s |
| `NoBackoff.cfg` | same | `FailuresArePaced` fails | 100 | 2 s |
| `ResumeWithoutSession.cfg` | same | `ResumeHasSession` fails | 1,241 | 2 s |
| `InvalidSeqLoop.cfg` | same | `Connects` fails | 29,032 (all) | 20 s |
| `DispatchAfterClose.cfg` | same | `NoCrash` fails | 161 | 2 s |
| `CloseCodeLost.cfg` | same | `CloseCodeKept` fails | 301 | 2 s |
| `HeartbeatReplyQueued.cfg` | same | `ReaderNeverLimited` fails | 77 | 2 s |
| `OrphanConnection.cfg` | same | `NoOrphans` fails | 19 | 2 s |
| `CloseStepRaises.cfg` | same | `CloseStopsConnect` fails | 6,327 | 5 s |
| `IdentifyAtResumeUrl.cfg` | same | `NewSessionAtDefault` fails | 4,753 | 2 s |
| `ThreadOutlivesLoop.cfg` | same | `ThreadsEnd` fails | 9,848 | 5 s |
| `ReopenClosedConnector.cfg` | same, with reopening | `ReopenLogsIn` fails | 167 | 2 s |
| `ReopenWithoutLoop.cfg` | same, with reopening | `HeartbeatHasLoop` fails | 1,376 | 2 s |
| `ReopenResumesOldSession.cfg` | same, with reopening | `LoggedInMeansReady` fails | 25,098 | 3 s |
| `OldLoopSurvivesClear.cfg` | same, with reopening | `OldLoopStops` fails | 207 | 2 s |

"(all)" means that TLC visited every state the model can reach. A failing run stops at the first error, so its number of
states varies a little between runs. All numbers are with two workers on a busy PC.

**Every action is taken.** `Coverage.cfg` takes all of them except `ThreadGivesUp`, which only exists as a fix and is
taken in `GatewayClient.cfg`. With everything fixed, `SeesDead` and `LimiterOpens` can't happen: they are parts of
`OldLoopSurvivesClear` and `HeartbeatReplyQueued`.

**Every property can fail.** Each one except `TypeOK` and `CloseCompletes` is the one that some bug config breaks.
`CloseCompletes` implies `CloseStopsConnect`, so the same two configs break it.

**Bounds.**

- *Faults.* Every bug shows with at most two. Three find nothing new in the invariants. Liveness was checked with two.
- *Openings.* Two, because the bugs in reopening are about what the first one leaves behind.
- *Sockets.* Three `DiscordWebSocket` objects at once: `Client.ws`, the one being opened, and an old one whose thread is
  about to end. If a fourth were needed, the model waits for that thread first. Four weren't tried.

## Assumptions that TLC doesn't check

- aiohttp 3.14 behaves as read in its source: `close()` wakes a task that is inside `receive()`, and that task sends the
  close frame. Closing the session closes every transport.
- Discord behaves as documented: close codes 1000 and 1001 end a session, 4007 asks for a new one, and RESUME needs a session
  ID. That a null ID is answered with 4002 is a guess from "invalid payload". No real Discord was contacted.
- Discord compresses payloads after an IDENTIFY with `compress: true` if the URL asked for no transport compression. The
  crash in `BareFallbackUrl` depends on this. The missing query string doesn't.
- Sending HELLO's heartbeat, IDENTIFY and RESUME doesn't suspend. It would only if 64 KiB were waiting to be written.

## Looked like bugs, but aren't

- **`_close` and a connection that is being opened.** `self.ws` is still the old socket then. The new one is closed anyway,
  because closing the aiohttp session closes its transport before anything else can run.
- **`on_disconnect` when `close()` is called while reading.** The same `AttributeError` as in `DispatchAfterClose` was
  expected. With aiohttp 3.14 `connect()` finishes first, so it doesn't happen
  (`dispatch_after_close_while_polling`). The model allows both orders.
- **The thread and the reader both close the socket.** The second close does nothing.
- **`GatewayRatelimiter.block` doesn't count a message that had to wait.** That is one message per wait, and the limit of 110
  leaves room for ten below Discord's 120.
- **`wait_until_ready()` never returns if the client is closed.** The client may be reopened and become ready later.

## Unsure

- **`connect(reconnect=False)` still reconnects** when the connection is lost or Discord asks for it
  (`reconnect_false_still_reconnects`). The docs read as if it shouldn't. The code may mean only failures that can't be
  resumed. This needs a decision, so it isn't counted as a bug.
- **Close code 4014** makes `connect()` raise without closing the client, unlike the other fatal codes. `async with` or
  `run()` closes it.

## Left out

- Sharding (`shard.py`), READY and member chunking (`state.py`), and voice. `_ready` is set at READY here.
- Real time. A pause is a state that ends some time later, so TLC can't tell 5 s from 1024 s.
- `reconnect=False`. It leads to the same `await self.close()` as a fatal close code, which is modeled.
- Python before 3.12, where `wait_for` runs `from_client` in a task of its own.
- A `clear()` before `close()` has returned, and more than one reopening.
