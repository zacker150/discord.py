# Webhook rate limiting

A TLA+ model of how discord.py sends requests to one webhook. TLA+ is a language for describing a system as states and
steps. TLC is a program that tries every possible order of those steps and reports any order that breaks a rule.

The code is in two files that are almost copies of each other:

- **async**: `AsyncDeferredLock` and `AsyncWebhookAdapter.request` in `discord/webhook/async_.py`. `Webhook` uses it, and
  so does every interaction response.
- **sync**: `DeferredLock` and `WebhookAdapter.request` in `discord/webhook/sync.py`. `SyncWebhook` uses it.

The classes, places and line numbers are those of commit `6a4a72e4`. The model finds 13 bugs in it. Four can hang a program
forever. With all fixes the model passes every check. One known hang stays, and the model does not cover it: an async
request that sends to its own webhook from an `aiohttp` trace callback (see [Known limits](#known-limits)).

## How the code works

This is commit `6a4a72e4`:

1. A request looks up a lock for its webhook, by id and token. The lookup table is a weak dictionary: an entry vanishes
   once nobody uses the lock.
2. It takes the lock, so requests to one webhook go out one at a time.
3. It tries up to 5 times. It tries again after a 5xx status, a 429 ("too many requests") and some lost connections, and
   sleeps before each new try. It keeps the lock while it sleeps.
4. A reply can say "0 requests left, resets in N seconds". The request then sleeps N seconds before it releases the lock.
   This is the *deferred delay*.

Async code has one lookup table for the whole process. Sync code has one per thread, so threads never share a lock. A sync
lock can therefore only ever be taken already if its own thread took it.

The fixed design stores when the limit of each webhook resets, in one table for all threads. Every try waits for that
time before it sends. The lock is released as soon as the call ends.

## What is modeled

- Async: up to 3 calls to one webhook, on 1 or 2 threads. Each thread runs one event loop after the other. A loop can end
  whenever no call runs on it, as with one `asyncio.run()` per message.
- Sync: 1 or 2 threads. A call can start another call from inside itself, again and again. This is what a logging handler,
  a `requests` response hook or a signal handler does when it sends to the same webhook. Async code can do this too, but
  the model does **not** contain it.
- The weak dictionary: which locks are still alive, and who can find them.
- Every kind of reply. The headers and the body arrive in separate steps (async). Any status, 429 included, can say
  "0 requests left". A time in it can be infinity.
- The two deadlines that a 429 can name: the reset time in the headers, and `retry_after` in the body. The
  deadlines of different calls are different times. All of them can pass in any order.
- Which of the two counts. The headers say when *all* requests of the limit are free again, and `retry_after` says when the
  *next* one is (measured, see [discord-behaviour.md](../discord-behaviour.md)). So `retry_after` counts. The headers count
  if the body has no usable `retry_after`, or never arrives.
- Lost connections: which error number the platform reports, whether the server handled the request before, and whether the
  request is safe to repeat. The connection can also end in the middle of the reply.
- Cancellation or a timeout at every `await` that can suspend (async). `KeyboardInterrupt` in the main thread, while it
  waits for the lock, for the reply or in a sleep (sync).
- `asyncio.Lock` as it works in CPython: first in, first out, tied to one loop, unable to wake another thread's loop, and
  taken without suspending when it is free.

Time is not a number. Each deadline passes in its own step, `DeadlinePasses`, and a wait ends once the deadlines that it
waits for have passed.

The constant `Fixed` holds the names of the fixes that are in place. `{}` is commit `6a4a72e4`. "As written" in the model
means that commit.

## Properties

| Property | In plain words | Kind |
|---|---|---|
| `EveryCallFinishes` | Every request that starts also ends. Nobody waits forever. Async requests made from inside another one are not covered. | liveness |
| `LockHasOwner` | If a lock is taken and can still be found, somebody will release it. | safety |
| `OneSenderPerLoop` | Two tasks on one event loop never send to the webhook at the same time. | safety |
| `NoEarlySend` | No request goes out while its thread knows that the limit has not reset. After a 429 that means: not before `retry_after`. | safety |
| `NoStaleDelay` | A wait starts only for limits that have not reset yet. | safety |
| `PromptInterrupt` | When a call is cancelled or interrupted, it ends at once. It does not wait for the limit first. | safety |
| `HonestResult` | The caller gets data or a documented error, never an internal `TypeError`, `RuntimeError` or `OverflowError`. | safety |
| `HarmlessResetsAreRetried` | If the connection is lost before a reply arrives, every request but a POST is retried while it has tries left. | safety |
| `NoAddedDuplicates` | No fix repeats a POST that the server already handled, where `6a4a72e4` would have stopped. | safety |
| `NoLogRecursion` | A thread never logs a rate limit warning from inside another one. | safety |

Seven properties fail on `6a4a72e4`. `OneSenderPerLoop`, `NoAddedDuplicates` and `NoLogRecursion` hold there. They guard
against bad fixes, and `CarelessNoLock`, `CarelessRetryAnyReset` and `CarelessUnguardedLog` show that they can fail.

**Fairness** is what the model assumes will happen sooner or later: the code takes its next step, each request gets a reply
or an error, and the limit resets. The model does *not* assume that a new call starts, that a cancellation arrives, that a
handler sends anything, that an event loop ends, or that another thread's event loop happens to wake up.

## Bugs

Commit `6a4a72e4` has these bugs. "async" lines are in `discord/webhook/async_.py`, "sync" lines in
`discord/webhook/sync.py`, "errors" lines in `discord/errors.py`. Each bug has a config with its name.

| Name | What goes wrong | Where | Trigger | Breaks | Severity |
|---|---|---|---|---|---|
| `LeakedLock` | The lock is never released, so later requests to that webhook wait forever. | async 121-123, sync 106-108 | A timeout, cancellation or Ctrl-C during the deferred delay. Another request must be waiting, or the exception must still be alive, as in an `except` block that sends again. | `EveryCallFinishes`, `LockHasOwner` | high |
| `CrossLoopLock` | All event loops in the process share one `asyncio.Lock`. The second loop is never woken, or gets `RuntimeError: ... is bound to a different event loop`. | async 146-152, 662 | Two threads, each with its own loop, session and `Webhook`, send to one webhook at the same time. | `EveryCallFinishes`, `HonestResult` | high |
| `SelfDeadlock` | The thread waits for a lock that it holds itself. | sync 135, 209 | Code that runs inside a request sends to the same `SyncWebhook`: a logging handler that gets the 429 warning, a response hook, or a signal handler. | `EveryCallFinishes` | high |
| `FalsyResponse` | After 5 failed tries the caller gets `RuntimeError('Unreachable code in HTTP handling.')` and not `DiscordServerError` or `HTTPException`. | sync 230 | Five 5xx or 429 replies. `requests.Response` counts as false for any 4xx or 5xx status. | `HonestResult` | medium |
| `Bad429Body` | The caller gets a `TypeError` or `KeyError`. | async 208-212, sync 204-208 | A 429 with a `Via` header whose body has no `retry_after`, or one that is not a number. For example an HTML page from a proxy. `discord/http.py` has part of the missing check. | `HonestResult` | medium |
| `ResetErrno` | A connection reset is not retried, although a retry does no harm. | async 229 | A reset during a GET or DELETE on Linux (errno 104) or on Windows' default event loop (errno 22). The code knows only 54 and 10054. | `HarmlessResetsAreRetried` | low |
| `ForgottenDelay` | The next request goes out before the limit resets. | async 214, sync 210 | The request that was told to wait is cancelled or interrupted. | `NoEarlySend` | low |
| `RetryBeforeReset` | The retry goes out before the limit resets, and wastes a try. | async 218, sync 214 | A 5xx reply that also says "0 requests left". | `NoEarlySend` | low |
| `LateInterrupt` | A cancellation or Ctrl-C reaches the caller only after the whole delay. | async 121-122, sync 106-107 | A reply said "0 requests left", and the call is interrupted before it ends, for example in the backoff after a 5xx. | `PromptInterrupt` | low |
| `StaleDelay` | The caller waits for a reset that has already passed. | async 121, sync 106 | A 5xx reply that says "0 requests left", then a good reply. The full delay is counted again from the end. | `NoStaleDelay` | low |
| `LimitHeaderLost` | The limit in the headers is ignored. | async 192-202 and 214, sync 190-198 and 210 | A timeout or broken connection after the headers but before the end of the body. Or a 429 that is not retried. | `NoEarlySend` | low |
| `EndlessDelay` | A time that is not a finite number is waited for. Async code waits forever, and so does every later request. Sync code gets an `OverflowError` or `ValueError`, also for a message that was delivered. | async 121, 196 and 214, sync 106, 192 and 210 | `retry_after` or a reset header is infinity (Python's JSON parser reads `1e999` as infinity) or NaN. A header that is missing or not a number raises `KeyError` or `ValueError` in the same place. | `EveryCallFinishes`, `HonestResult` | low |
| `OddErrorBody` | The caller gets a `TypeError` or `AttributeError` from inside `HTTPException`. | errors 95-110 and 135-149 | An error reply whose JSON is not what Discord documents: a number or `true`, a null `message`, `errors` that is a list, or a null `message` in `_errors`. This affects `discord/http.py` too. | `HonestResult` | low |

One more effect of the deferred delay goes away with the same fix. `asyncio.wait_for(webhook.send(...), 5)` can time out
although the message was delivered, because `send` returns only after the delay. A caller that sends again posts the message
twice.

### What happens to a POST when the connection is lost

A lost connection does not tell whether the server handled the request. A second POST can post the message twice. Discord
recognises a message of a bot by its nonce, see [A lost reply](../http-ratelimit/README.md#a-lost-reply), but a message of a
webhook has none.

- In `6a4a72e4` the async code repeats any request, POST included, if the errno is 54 (macOS) or 10054 (Windows with
  `SelectorEventLoop`). If the server handles each POST and then resets the connection, it gets the same message **5
  times**. Measured on Windows with `SelectorEventLoop`.
- On Linux, on Windows' default loop, and in all sync code, a POST is sent once and the caller gets the error.
- The `ResetErrno` fix leaves both as they are. It adds a retry only for requests that aren't a POST.
- No error proves that nothing was sent, not even `aiohttp.ClientConnectorError`. The server can handle the POST and answer
  with a redirect, and then the connection to the new address fails. Redirects don't matter to the fix, because it looks at
  the method that the caller asked for, and never adds a retry of a POST.
- A 5xx reply is retried for every method, on every platform. That is a separate decision of the library.

### Fixes

This is what each name in `Fixed` stands for.

| Name | Fix |
|---|---|
| `LeakedLock`, `ForgottenDelay`, `RetryBeforeReset`, `StaleDelay`, `LateInterrupt` | One fix for all five, called `KeepDeadline` in the model. Store the time of the reset in a table, for each webhook, and keep the latest one. After taking the lock and before each try, wait until that time has passed. Remove `AsyncDeferredLock` and `DeferredLock`: a call no longer waits when it ends. |
| `LimitHeaderLost` | Store the limit before reading the body. For a 429, read the body first, and store the time in the headers only if the body names no usable `retry_after` or doesn't arrive. Sync code passes `stream=True` to `requests`, which otherwise reads the body before the code can see the headers. |
| `Bad429Body` | Raise `HTTPException` unless the body is a JSON object whose `retry_after` is a number. |
| `EndlessDelay` | A `retry_after` that is not a finite number raises `HTTPException`, like any other odd body. A reset header without a usable time is ignored, because the request itself may have worked. Both checks are in `discord/utils.py`. Finite numbers have no upper limit. |
| `OddErrorBody` | `HTTPException` accepts any JSON value. It shows odd parts as text. The text of normal errors stays the same. |
| `FalsyResponse` | `if response is not None:`. |
| `ResetErrno` | Keep the check of the number. Also retry if the method is not POST and the connection was lost, in async and sync code: see [below](#a-lost-reply). |
| `CrossLoopLock` | One dictionary of locks per event loop, in a `WeakKeyDictionary`. A plain key would keep a loop alive that was dropped without `close()`. |
| `SelfDeadlock` | `threading.RLock()`. Skip the 429 warning if this thread is already logging one: a flag on the adapter, which is per thread already. Store the reset time before logging. |

The table of reset times:

- It uses `time.monotonic()`, which is the same for all threads and event loops. So it survives the end of a loop, and
  `asyncio.run()` for each message sends nothing too early, also with a new thread each time.
- There is one table for all async webhooks and one for all sync webhooks. The two don't know each other.
- A lock protects each update, because reading the old time and storing the later one are two steps.
- Each update looks at all times, and drops those that have passed. This takes 50 µs if 1,000 webhooks are limited at the
  same moment, and 0.9 ms for 10,000. For comparison, one request takes about 400 µs of processor time.
- There is no size limit and no longest wait.
- Sync threads still have their own locks, but they share the table. Threads that wait for the same reset send together
  (see [Known limits](#known-limits)).
- A wait looks at the clock again after each sleep, and goes on if the limit has moved. If the clock did not move during a
  sleep, the wait is over. A program under test may have frozen `time.monotonic()`, and would wait forever.

`6a4a72e4` retries a 429 without a look at its reset header. The `LimitHeaderLost` fix reads it, so an odd header must not
become a new error there. That fix needs the one for `EndlessDelay`.

After a 429, three rules are possible. This is what they cost if another program has just used up the limit of 5 requests per
2 seconds. "Threads" have one request each, and "one loop" sends one after the other. Averages of 200 runs with the
fakes in `tests/fakes`, where a request takes 60 to 200 ms. The times are until the first and the last one is delivered.

| Requests | `retry_after` counts (the fix) | The later of both times counts | `retry_after` also replaces what other replies said |
|---|---|---|---|
| Discord's limit, which frees one request every 0.4 s: | | | |
| 1 | 1 429, 0.6 s | 1 429, 2.1 s | 1 429, 0.6 s |
| 2, one loop | 1 429, 0.6 and 2.4 s | 1 429, 2.1 and 2.2 s | 1 429, 0.6 and 2.4 s |
| 10, one loop | 1 429, 0.6 and 5.2 s | 1 429, 2.1 and 5.0 s | 1 429, 0.6 and 5.2 s |
| 2 threads | 2.9 429s, 0.6 and 2.3 s | 2 429s, 2.1 and 2.1 s | 2.9 429s, 0.6 and 1.3 s |
| 10 threads | 22.6 429s, 0.6 and 4.7 s | 15 429s, 2.0 and 4.2 s | 37.1 429s, **4.7 requests fail** |
| 20 threads | 65 429s, **3.8 requests fail** | 50 429s, none fails | 87.1 429s, **14.8 requests fail** |
| A limit that frees all 5 at once, any number of requests: | the same | the same | the same |

The table of reset times therefore keeps the latest time that any reply named. The only exception is the time in the headers of
a 429 that also names `retry_after`. A request that is delivered with "0 requests left" makes the other threads wait for the full reset, so they don't
use up their 5 tries on one free request at a time.

All parts of the `SelfDeadlock` fix are needed. With the `RLock` alone, a handler that is rate limited too calls itself
until `RecursionError` (`CarelessUnguardedLog.cfg`). Logging after the lock is released recurses in the same way. With the
flag, a request logs at most 5 warnings, and the requests that a handler sends for them log none. If the deadline is stored
only after logging, the handler's own request goes out too early, and the outer one waits too long
(`CarelessLateDeadline.cfg`).

The lock and the table are both needed. Without the lock, tasks that wait for the same reset all send at once
(`CarelessNoLock.cfg`). A deadline that is kept in the event loop, for example as a timer that releases the lock, is lost
when the loop ends (`CarelessPerLoopDeadline.cfg`). Waiting at the end of the call as well delays Ctrl-C until the limit
resets (`CarelessSleepOnExit.cfg`).

## The library with the fixes

`tests/test_webhook_ratelimit.py` tests each fix with a fake network and a fake clock. `tests/test_webhook_end_to_end.py`
sends messages with real `aiohttp` and `requests` sessions to a webhook API on 127.0.0.1. Run them from the root of the
repository with `python -m pytest tests`. They need `requests`, which is in the `test` extra.

The tests also cover what the model leaves out:

- a clock that stands still, two threads that store a time at the same moment, times that are too long for `time.sleep`,
  and webhooks that differ only in the id or the token
- 8 threads that create and drop 200 event loops at the same time
- ten kinds of odd error bodies, in a 404. The model has one kind, in a 429.
- the same bodies in a 429
- every odd time in the table below. The model has only the infinite one.

### Behavior that differs from `6a4a72e4`

- A call returns as soon as it has its result. In `6a4a72e4` it returns after the delay. The next call waits instead.
- The last request of a **process** does not wait for the reset, so a new process does not know the limit. If a script
  sends one message and is started again at once, the first try can get a 429. It is retried after `retry_after`.
- After the fifth 429 the error comes at once, not after another wait.
- Several event loops can use one webhook at the same time.
- A logging handler, response hook or signal handler can send to the webhook whose request it runs in. The warnings about
  429s that such a handler gets itself are not logged.
- After 5 failed tries, `SyncWebhook` raises `DiscordServerError` or `HTTPException`, like `Webhook`.
- `HTTPException` accepts any JSON body. For bodies that Discord documents, its text and code are the same as before.
- A 429 without a usable `retry_after` raises `HTTPException`.
- A time that is not a finite number is not waited for. If the `speed` extra is installed, `Webhook` raises
  `JSONDecodeError` for such a number in a body, because `orjson` refuses the body. This is so in `6a4a72e4` too.

  | Value | In `retry_after` | In a reset header |
  |---|---|---|
  | infinity, NaN, a number too large for a float | `HTTPException` | ignored |
  | `true`, `false` | `HTTPException` | - |
  | text, or missing | `HTTPException` | ignored |
  | negative | the time has passed: try again at once | the time has passed: no wait |
- The reset time in the headers counts also if the body never arrives. For a 429 it counts only if the body names no usable
  `retry_after`.
- `Webhook` and `SyncWebhook` repeat everything but a POST after a lost connection, on every platform.

### A lost reply

A connection can end before the reply arrives. Discord may have handled the request by then. In this section, "before" means
the library without these repeats.

| Call | Before | Now |
|---|---|---|
| `Webhook.fetch`, `Webhook.delete`, `fetch_message`, `delete_message` | repeated after a connection reset, but not if the connection was closed in an orderly way or in the middle of the reply | repeated in all these cases |
| `Webhook.edit`, `edit_message` | error | repeated |
| all of these for a `SyncWebhook` | error | repeated |
| `send` | error | error |
| anything of a `Webhook`, if the errno is 54 or 10054 | repeated | repeated |

The same goes for the follow-ups of an interaction and for `Interaction.edit_original_response`, which use the same routes. The
first response to an interaction is a POST.

None of the PATCH and DELETE routes does more the second time: an edit sets the same values, and files of an edit are there once. If
another edit was made in between, the repeated one overwrites it. Only a deletion finds nothing any more, so **`delete` and
`delete_message` can raise `NotFound` although they worked.** The library
doesn't take that for a success, because it can also mean that the webhook is gone while its message is still there. A
deletion after a 5xx ends in the same way, as before.

What counts as a lost reply is in `_is_connection_lost`, once in `discord/http.py` for `aiohttp`, and once in
`discord/webhook/sync.py` for `requests`. The latter puts the error of `urllib3` into its own: a `ProtocolError` is a lost
connection. A timeout and a connection that was never made aren't. These raise the error as before. `SyncWebhook` has no timeout of
its own. If closing the client is what ended the connection, the caller gets the error of the connection at once.

Behind a proxy, `urllib3` closes the connection and then no longer knows that it got through. So `requests` raises
`ProxyError: Unable to connect to proxy` for a lost reply as well. The error inside of that one tells the cases apart. This is
what a real proxy gives with `urllib3` 1.26.5, 1.26.20, 2.0.7, 2.2.3, 2.5.0 and 2.8.1:

| What happens | The error inside | Repeated |
|---|---|---|
| The proxy can't be reached | `NewConnectionError` or `ConnectTimeoutError` | no |
| The proxy answers 407 or 502 | `OSError('Tunnel connection failed: ...')` | no |
| The reply is lost | `RemoteDisconnected` or `ConnectionResetError` | yes, except for a POST |
| The proxy hangs up without an answer | as for a lost reply, in some versions with another error around it | yes, except for a POST. Nothing was sent, so this does no harm. |

Limit: `urllib3` 1.x doesn't tell that a reply with a `Content-Length` broke off in the middle, with and without a proxy. Then
the call raises the error of `json.loads`, as before.

### A client that is closed

Interactions, and webhooks that a client has fetched or made, use the HTTP session of that client. `Client.close` closes it
after all cleanup. In this section, "before" means commit `42bdac57`, which has all fixes above.

A call that waits at that moment can't be sent any more. Before, it found out only after its wait, for example for the rate limit:
then `aiohttp` raised `RuntimeError: Session is closed`. Now it raises a `RuntimeError` with that text as soon as the session is
closed. It was never sent by the next start of the client, because a call keeps the session that it was given.
`Interaction.followup` was an exception: its first use took the session that the client had then. Now it has that of the interaction.

`discord/http.py` has a table from each session of a client to its opening (`_openings`), see
[A client that is closed](../http-ratelimit/README.md#a-client-that-is-closed). A session that is not in it belongs to the user.
Calls with such a session go on when a client is closed, and so does `SyncWebhook`.

`WebhookReopen.tla` adds closing to `WebhookRatelimit.tla`. All properties above still hold, and these two:

| Property | In plain words | Kind |
|---|---|---|
| `EndsWithClient` | No limit passes while somebody waits for a call of a closed client. | safety |
| `SentByOwnClient` | A call on a closed session sends nothing. | safety |

`Others` has the calls that use another session. `Slips` is `{}` for the library as it is here, and `{"LookAgain"}` for the code
before. `tests/test_closed_requests.py` checks the same on the real code.

## Configs

| Config | `Fixed` | Expected result | Distinct states |
|---|---|---|---|
| `WebhookRatelimit.cfg` | all fixes | no error | 789,530 |
| `Reentry.cfg` | all fixes, sync, 1 thread, 4 calls, 3 tries | no error | 130,042 |
| `AsWritten.cfg` | nothing | fails: `HarmlessResetsAreRetried` (the first one found) | about 100 |
| `LeakedLock.cfg` | all but `KeepDeadline`, async | fails: `EveryCallFinishes` | about 79,000 |
| `LeakedLockSync.cfg` | all but `KeepDeadline` and `SelfDeadlock`, sync | fails: `EveryCallFinishes` | about 4,600 |
| `LeakedLockState.cfg` | all but `KeepDeadline` | fails: `LockHasOwner` | about 840 |
| `ForgottenDelay.cfg` | all but `KeepDeadline`, async, 1 try | fails: `NoEarlySend` | about 2,800 |
| `RetryBeforeReset.cfg` | all but `KeepDeadline`, async, no cancellation | fails: `NoEarlySend` | about 950 |
| `StaleDelay.cfg` | all but `KeepDeadline`, no cancellation | fails: `NoStaleDelay` | about 730 |
| `LateInterrupt.cfg` | all but `KeepDeadline` | fails: `PromptInterrupt` | about 240 |
| `CrossLoopLock.cfg` | all but this one, async | fails: `EveryCallFinishes` | about 4,600 |
| `SelfDeadlock.cfg` | all but this one, sync | fails: `EveryCallFinishes` | about 3,900 |
| `FalsyResponse.cfg` | all but this one, sync | fails: `HonestResult` | about 14,000 |
| `Bad429Body.cfg` | all but this one | fails: `HonestResult` | about 820 |
| `OddErrorBody.cfg` | all but this one | fails: `HonestResult` | about 810 |
| `ResetErrno.cfg` | all but this one, async | fails: `HarmlessResetsAreRetried` | about 75 |
| `LimitHeaderLost.cfg` | all but this one, async | fails: `NoEarlySend` | about 950 |
| `LimitHeaderLostSync.cfg` | all but this one, sync | fails: `NoEarlySend` | about 370 |
| `EndlessDelay.cfg` | all but this one, async | fails: `EveryCallFinishes` | about 78,000 |
| `EndlessDelaySync.cfg` | all but `EndlessDelay` and `KeepDeadline`, sync | fails: `HonestResult` | about 600 |
| `CarelessRetryAnyReset.cfg` | all, and every reset is retried | fails: `NoAddedDuplicates` | about 100 |
| `CarelessLastDeadline.cfg` | all, but the table keeps the last deadline, not the latest one | fails: `NoEarlySend` | about 38,000 |
| `CarelessLastHeader.cfg` | the same, with no 429, so that all times are from headers | fails: `NoEarlySend` | about 15,000 |
| `CarelessPerLoopDeadline.cfg` | all, but the deadlines end with the event loop, async | fails: `NoEarlySend` | about 2,400 |
| `CarelessSleepOnExit.cfg` | all, and a call also waits for the limit when it ends | fails: `PromptInterrupt` | about 220 |
| `CarelessNoLock.cfg` | all, but without the lock, async | fails: `OneSenderPerLoop` | about 30 |
| `CarelessLateDeadline.cfg` | all, but `retry_after` is stored after logging, sync | fails: `NoStaleDelay` | about 6,800 |
| `CarelessUnguardedLog.cfg` | all, without the logging flag, sync | fails: `NoLogRecursion` | about 65,000 |

These use `WebhookReopen.tla`, with all fixes, async code, 1 event loop, 3 calls, 2 tries and 1 cancellation:

| Config | Setup | Expected result | Distinct states |
|---|---|---|---|
| `Reopen.cfg` | all calls use the session that is closed | no error | 1,800 |
| `ReopenNext.cfg` | the last call uses the session of the next start | no error | 1,792 |
| `ReopenOthers.cfg` | the first call uses a session of the user | no error, but `EndsWithClient` is left out | 2,046 |
| `ReopenWaitsOn.cfg` | the code before | fails: `EndsWithClient` | about 270 |
| `KnownLimitOthers.cfg` | like `ReopenOthers.cfg` | fails: `EndsWithClient`, see [Known limits](#known-limits) | about 290 |

A failing run stops at the first error, so its count depends on the number of workers and changes from run to run.
`LeakedLockSync.cfg` also leaves out the `SelfDeadlock` fix, because the `RLock` hides the sync leak.
`EndlessDelaySync.cfg` also leaves out `KeepDeadline`. With that fix, sync code sleeps in parts that `time.sleep` accepts. So it
raises no `OverflowError` for infinity, but waits forever, like async code.

Run from this directory, with `tla2tools.jar` from the TLA+ project:

```
java -Xmx2500m -XX:+UseParallelGC -cp tla2tools.jar tlc2.TLC -workers 2 -config WebhookRatelimit.cfg WebhookRatelimit.tla
java -Xmx2500m -XX:+UseParallelGC -cp tla2tools.jar tlc2.TLC -workers 2 -config LeakedLock.cfg WebhookRatelimit.tla
```

Add `-coverage 1` to see how often each step was taken. In `WebhookRatelimit.cfg` every step is taken except three
that only `6a4a72e4` has: `StrayWake` (two event loops share a lock), and `ExitDelayDone` and `CancelExitDelay` (a
call waits when it ends).

### Why these sizes are enough

The configs use 3 calls, 2 tries and 1 cancellation, and 2 threads.

- 3 calls give one that holds the lock, one that waits and one that arrives later.
- 2 tries give a first try and a last try. The code treats all tries before the last one alike.
- `Reentry.cfg` has more calls and tries, so that a handler sends several times during one request. How deep handlers nest
  does not depend on the number of calls: `NoLogRecursion` says that a second level is never entered. It has one
  thread, because the other configs cover two.
- 2 threads give one that learns a limit and one that doesn't know it. The table of reset times is all that they share.
- Calls on one thread start in number order, and threads are sorted. This drops only mirror images of the same run.

The fixed design also passes with larger sizes: 3 calls, 3 tries and 2 cancellations (2,358,558 distinct states), and
`Reentry.cfg` with 5 calls (412,098 distinct states).

## Assumptions that TLC does not check

- `asyncio.Lock`, `threading.RLock` and `WeakValueDictionary` work as documented.
- A dead lock leaves the weak dictionary at once. CPython does this by counting references.
- Every request ends at some point. aiohttp has a 5 minute default timeout. `requests` has **no** default timeout, so a
  silent server can hang a sync request.
- `reset_after` and `retry_after` are correct if they are finite numbers.
- The dictionary of event loops is used by several threads at once. This is safe under CPython's global lock, and each
  thread only adds its own loop. Python without the global lock is not tested.
- `time.monotonic()` runs at the same speed in all threads, and an update of the table of reset times is one step.
- Timers are exact. A timer may fire up to one tick of its clock early. If the clock has moved, the fixed code waits for
  the rest.
- One request of the model may be two on the wire: aiohttp itself repeats a GET or DELETE once after a lost connection.

## Known limits

These remain with all fixes. Removing them would cost more than it gives.

- **An async request that sends to its own webhook from inside itself hangs, with or without the fixes.** The trace callbacks
  of an `aiohttp` session are awaited in the middle of the request. If one of them awaits a request to the same webhook, the
  inner request waits for the lock, and the outer one waits for the inner one. Every later request to that webhook hangs
  too. For `on_request_start`, `on_request_end` and `on_response_chunk_received`, the timeout of the session does not end
  this. For `on_request_headers_sent` and the two `on_connection_create` callbacks it does. Cancelling the outer request
  always does, for example with `asyncio.wait_for`. `asyncio` has no re-entrant lock, and writing one is not a small fix.
  **The model does not cover this:** its calls from inside another call are sync only. Send from such a callback with
  `asyncio.create_task` and don't wait for the task.
- **Threads and event loops that wait for the same reset send together.** They share the reset time but not the lock. The
  first ones get through, the others get a 429, and each 429 uses up one of the 5 tries. So with many threads some requests
  still fail, as in `6a4a72e4`. On Discord's limit this starts between 15 and 20 threads. Measured with a local server that accepts 2 requests per second and takes 50 ms for each:

  | 20 requests to one webhook from | With all fixes | `6a4a72e4` |
  |---|---|---|
  | 20 sync threads at once | 10 delivered, 10 fail, 70 429s | 10 delivered, 10 fail, 70 429s |
  | 20 sync threads, 30 ms apart | 12 delivered, 8 fail, 61 429s | 10 delivered, 10 fail, 70 429s |
  | 4 event loops with 5 tasks each | 20 delivered, 19 429s | 5 delivered, 15 fail |
  | 2 event loops with 10 tasks each | 20 delivered, 6 429s | 1 delivered, 19 fail or hang |
  | 1 event loop with 20 tasks | 20 delivered, no 429 | 20 delivered, no 429 |

  With 5 requests per 2 seconds and 100 ms, all 20 threads get through. To send a lot to one webhook, use one event loop
  or one thread.
- **A call of a closed client can wait behind a call with another session.** Both are for the same webhook, and the other one has
  the lock. The call of the closed client gets its error when it is its turn. It sends nothing. `KnownLimitOthers.cfg` shows this.
  It takes one webhook that is used with the client's session and with one of the user's.
- **A POST can be sent twice after a connection reset**, if the errno is 54 or 10054, and after a 5xx. The
  fixes don't change this. See [above](#what-happens-to-a-post-when-the-connection-is-lost).
- **A `send` whose reply is lost raises an error, although the message may be there.** The library can't find out, and a webhook's
  message has no nonce. If the caller sends it again, it can be there twice.
- **A finite but absurd time is taken at its word.** After `retry_after: 1e12` every request to that webhook waits that
  long, until the program restarts.
- **`CommandSyncFailure` still expects the documented shape** of `errors`. `CommandTree.sync` raises it only for error code
  50035.
- **An event loop must allow weak references and be hashable.** The `CrossLoopLock` fix needs both. Every subclass of
  `asyncio.AbstractEventLoop` allows weak references, and is hashable unless it defines `__eq__` without `__hash__`. The
  loops of `asyncio`, `uvloop`, `winloop` and `rloop` work.
- **Sync code never repeats a POST after a lost connection**, also not after errno 54 and 10054. That is the better behavior, and
  async code differs. There was a check for these numbers, but it was never true: `requests` puts the real error two levels deep inside
  its own, so `e.errno` is `None`.
- **A signal handler that sends to the webhook just before the outer request starts to sleep** makes the outer one wait
  longer than needed. The window is between working out the delay and calling `time.sleep`. It never sends early.
- **There is no order between threads.** When the limit resets, any waiting thread may send first. A thread can lose this race
  more than once while others keep sending.

## Looked like bugs, but aren't

- **Threads don't share the sync lock.** The adapter is thread-local on purpose (commits a6f7213c and 658b61d4). The cost:
  threads that send to one webhook get 429s together. A shared lock would be worse. A response hook that starts a thread,
  sends to the same webhook from it and waits for it works, and would hang with a shared lock. The fixed design shares only
  the reset times.
- **Two async tasks creating two locks.** There is no `await` between lookup, creation and taking a free lock, so one loop
  can't do it.
- **The weak dictionary dropping a lock in use.** Every request that holds or waits for the lock keeps it alive.
- **Sleeping after the last failed try.** It wastes up to 9 seconds after a 5xx, but `discord/http.py` does the same.
- **A 429 without a `Via` header is not retried.** This is on purpose: it means a Cloudflare ban.
- **One lock for all routes of a webhook.** Discord counts them separately, so this can be slower than needed. It is safe.
- **One `asyncio.run()` per message.** In `6a4a72e4` each call holds its loop open until the limit resets, so the next loop
  needs no memory of it. In the fixed design the table remembers it.
- **`ValueError` from `time.sleep` with a negative delay (sync).** It needs a reply with "0 requests left" but no
  `X-Ratelimit-Reset-After`. Discord documents that it always sends both. The fixed design covers it.

## Left out

- Ctrl-C between two bytecodes, for example right after `acquire()` and before the `with` body. Python code can't fully
  prevent this. Ctrl-C during a call that was made from inside another call is left out too. So is a
  signal handler that sends to a webhook in the middle of an update of the table of reset times.
- A response hook that sends through the session it is attached to, every time. It never ends, with or without discord.py.
  The same is true for a handler that sends `DEBUG` records, because each request logs one.
- Two threads with event loops that create the lock for a webhook at the same instant. The `CrossLoopLock` fix covers it.
- A 429 whose headers don't say "0 requests left" and whose body is lost, such as a global limit. The limit is then
  not stored.
- A body that is labeled JSON but is not valid JSON. It raises `JSONDecodeError` for any status. For `orjson`, which
  the `speed` extra installs and the async code uses, a number that is too large is not valid either. The async code shares
  this with `discord/http.py`.
- Two processes that send to one webhook. They share nothing, with or without the fixes.
- Discord's global rate limit across webhooks, and the bot's REST limiter in `discord/http.py`.
