# Webhook rate limiting

A TLA+ model of how discord.py sends requests to one webhook. TLA+ is a language for describing a system as states and
steps. TLC is a program that tries every possible order of those steps and reports any order that breaks a rule.

The code is in two files that are almost copies of each other:

- **async**: `AsyncDeferredLock` and `AsyncWebhookAdapter.request` in `discord/webhook/async_.py`. `Webhook` uses it, and
  so does every interaction response.
- **sync**: `DeferredLock` and `WebhookAdapter.request` in `discord/webhook/sync.py`. `SyncWebhook` uses it.

Result: 13 bugs. Each one is reproduced against the real code. Four can hang a program forever. The proposed design
passes every check. One known hang stays, and the model does not cover it: an async request that sends to its own webhook
from an `aiohttp` trace callback (see [Known limits](#known-limits)). `fix.patch` holds the proposed fixes. It is not
applied to `discord/`.

## How the code works

1. A request looks up a lock for its webhook, by id and token. The lookup table is a weak dictionary: an entry vanishes
   once nobody uses the lock.
2. It takes the lock, so requests to one webhook go out one at a time.
3. It tries up to 5 times. It tries again after a 5xx status, a 429 ("too many requests") and some connection resets, and
   sleeps before each new try. It keeps the lock while it sleeps.
4. A reply can say "0 requests left, resets in N seconds". The request then sleeps N seconds before it releases the lock.
   This is the *deferred delay*.

Async code has one lookup table for the whole process. Sync code has one per thread, so threads never share a lock. A sync
lock can therefore only ever be taken already if its own thread took it.

The proposed design stores when the limit of each webhook resets, in one table for all threads. Every try waits for that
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
- The two deadlines that a 429 can name: the reset time in the headers, and `retry_after` in the body. Either can be the
  later one.
- Connection resets: which error number the platform reports, whether the server handled the request before the reset, and
  whether the request is safe to repeat.
- Cancellation or a timeout at every `await` that can suspend (async). `KeyboardInterrupt` in the main thread, while it
  waits for the lock, for the reply or in a sleep (sync).
- `asyncio.Lock` as it works in CPython: first in, first out, tied to one loop, unable to wake another thread's loop, and
  taken without suspending when it is free.

Time is not a number. Each deadline passes in its own step, `DeadlinePasses`, and a wait ends once the deadlines that it
waits for have passed.

The constant `Fixed` holds the names of the fixes that are in place. `{}` is the code as it is.

## Properties

| Property | In plain words | Kind |
|---|---|---|
| `EveryCallFinishes` | Every request that starts also ends. Nobody waits forever. Async requests made from inside another one are not covered. | liveness |
| `LockHasOwner` | If a lock is taken and can still be found, somebody will release it. | safety |
| `OneSenderPerLoop` | Two tasks on one event loop never send to the webhook at the same time. | safety |
| `NoEarlySend` | No request goes out while its thread knows that the limit has not reset. | safety |
| `NoStaleDelay` | A wait for the limit starts only if the limit has not reset yet. | safety |
| `PromptInterrupt` | When a call is cancelled or interrupted, it ends at once. It does not wait for the limit first. | safety |
| `HonestResult` | The caller gets data or a documented error, never an internal `TypeError`, `RuntimeError` or `OverflowError`. | safety |
| `HarmlessResetsAreRetried` | If a connection is reset during a GET or DELETE, the async code retries while it has tries left. | safety |
| `NoAddedDuplicates` | No fix repeats a POST that the server already handled, where today's code would have stopped. | safety |
| `NoLogRecursion` | A thread never logs a rate limit warning from inside another one. | safety |

Seven properties fail on the code as it is. `OneSenderPerLoop`, `NoAddedDuplicates` and `NoLogRecursion` hold today. They
guard against bad fixes, and `CarelessNoLock`, `CarelessRetryAnyReset` and `CarelessUnguardedLog` show that they can fail.

**Fairness** is what the model assumes will happen sooner or later: the code takes its next step, each request gets a reply
or an error, and the limit resets. The model does *not* assume that a new call starts, that a cancellation arrives, that a
handler sends anything, that an event loop ends, or that another thread's event loop happens to wake up.

## Bugs

"async" lines are in `discord/webhook/async_.py`, "sync" lines in `discord/webhook/sync.py`, "errors" lines in
`discord/errors.py`.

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
| `LimitHeaderLost` | The limit in the headers is ignored. | async 192-202 and 214, sync 190-198 and 210 | A timeout or broken connection after the headers but before the end of the body (async). A 429 that is not retried. Or a 429 whose headers name a later time than `retry_after`. | `NoEarlySend` | low |
| `EndlessDelay` | A time that is not a finite number is waited for. Async code waits forever, and so does every later request. Sync code gets an `OverflowError` or `ValueError`, also for a message that was delivered. | async 121, 196 and 214, sync 106, 192 and 210 | `retry_after` or a reset header is infinity (Python's JSON parser reads `1e999` as infinity) or NaN. A header that is missing or not a number raises `KeyError` or `ValueError` in the same place. | `EveryCallFinishes`, `HonestResult` | low |
| `OddErrorBody` | The caller gets a `TypeError` or `AttributeError` from inside `HTTPException`. | errors 95-110 and 135-149 | An error reply whose JSON is not what Discord documents: a number or `true`, a null `message`, `errors` that is a list, or a null `message` in `_errors`. This affects `discord/http.py` too. | `HonestResult` | low |

One more effect of the deferred delay goes away with the same fix. `asyncio.wait_for(webhook.send(...), 5)` can time out
although the message was delivered, because `send` returns only after the delay. A caller that sends again posts the message
twice.

### What happens to a POST when the connection is reset

A reset does not tell whether the server handled the request. A second POST can post the message twice.

- Today the async code repeats any request, POST included, if the errno is 54 (macOS) or 10054 (Windows with
  `SelectorEventLoop`). If the server handles each POST and then resets the connection, it gets the same message **5
  times**. Measured on Windows with `SelectorEventLoop`.
- On Linux, on Windows' default loop, and in all sync code, a POST is sent once and the caller gets the error.
- The proposed fix leaves both as they are. It adds a retry only for GET and DELETE, and only in async code.
- No error proves that nothing was sent, not even `aiohttp.ClientConnectorError`. The server can handle the POST and answer
  with a redirect, and then the connection to the new address fails. Redirects don't matter to the fix, because it looks at
  the method that the caller asked for, and never adds a retry of a POST or PATCH.
- A 5xx reply is retried for every method, on every platform. That is a separate decision of the library.

### Smallest fixes

The model contains exactly these changes. `fix.patch` has them all: 118 lines added and 95 removed. Apply it from the root
of the repository with `git apply specs/webhook-ratelimit/fix.patch`.

| Name | Fix |
|---|---|
| `LeakedLock`, `ForgottenDelay`, `RetryBeforeReset`, `StaleDelay`, `LateInterrupt` | One fix for all five, called `KeepDeadline` in the model. Store the time of the reset in a table, for each webhook, and keep the latest one. After taking the lock and before each try, wait until that time has passed. Remove `AsyncDeferredLock` and `DeferredLock`: a call no longer waits when it ends. |
| `LimitHeaderLost` | Store the limit before reading the body, and for a 429 too: drop `and response.status != 429`. |
| `Bad429Body` | Raise `HTTPException` unless the body is a JSON object whose `retry_after` is a number. |
| `EndlessDelay` | A `retry_after` that is not a finite number raises `HTTPException`, like any other odd body. A reset header without a usable time is ignored, because the request itself may have worked. Both checks are in `discord/utils.py`. Finite numbers have no upper limit. |
| `OddErrorBody` | `HTTPException` accepts any JSON value. It shows odd parts as text. The text of normal errors stays the same. |
| `FalsyResponse` | `if response is not None:`. |
| `ResetErrno` | Keep today's check. Also retry if the method is GET or DELETE, and the error or its direct cause (`__cause__`) is a `ConnectionResetError`. |
| `CrossLoopLock` | One dictionary of locks per event loop, in a `WeakKeyDictionary`. A plain key would keep a loop alive that was dropped without `close()`. |
| `SelfDeadlock` | `threading.RLock()`. Skip the 429 warning if this thread is already logging one: a flag on the adapter, which is per thread already. Store the reset time before logging. |

The table of reset times:

- It uses `time.monotonic()`, which is the same for all threads and event loops. So it survives the end of a loop, and
  `asyncio.run()` for each message sends nothing too early, also with a new thread each time.
- There is one table for all async webhooks and one for all sync webhooks. The two don't know each other.
- A lock protects each update, because reading the old time and storing the later one are two steps.
- Each update drops the times that have passed. There is no size limit and no longest wait.
- Sync threads still have their own locks, but they share the table. With 20 threads and 2 requests per window, all 20
  requests get through without a 429. On the current code 10 of them fail after 5 tries.

What changes for a caller:

- A call returns as soon as it has its result. Today it returns after the delay, in async and in sync code. The next call
  waits instead.
- The last request of a **process** no longer waits for the reset, so a new process does not know the limit. If a script
  sends one message and is started again at once, the first try can get a 429. It is retried after `retry_after`.
- After the fifth 429 the error comes at once, not after another wait.

How `fix.patch` treats odd times:

| Value | In `retry_after` | In a reset header |
|---|---|---|
| infinity, NaN, a number too large for a float | `HTTPException` | ignored |
| `true`, `false` | `HTTPException` | - |
| text, or missing | `HTTPException` | ignored |
| negative | the time has passed: try again at once | the time has passed: no wait |

The model has only the infinite time, and an odd error body only in a 429. The tests cover the other cases.

Today a 429 is retried without a look at its reset header. The `LimitHeaderLost` fix reads it, so an odd header must not
become a new error there. A guard test checks this.

All parts of the `SelfDeadlock` fix are needed. With the `RLock` alone, a handler that is rate limited too calls itself
until `RecursionError` (`CarelessUnguardedLog.cfg`). Logging after the lock is released recurses in the same way. With the
flag, a request logs at most 5 warnings, and the requests that a handler sends for them log none. If the deadline is stored
only after logging, the handler's own request goes out too early, and the outer one waits too long
(`CarelessLateDeadline.cfg`).

The lock and the table are both needed. Without the lock, tasks that wait for the same reset all send at once
(`CarelessNoLock.cfg`). A deadline that is kept in the event loop, for example as a timer that releases the lock, is lost
when the loop ends (`CarelessPerLoopDeadline.cfg`). Waiting at the end of the call as well delays Ctrl-C until the limit
resets (`CarelessSleepOnExit.cfg`).

### Reproductions

The tests use the real library code with a fake network, a fake clock or a local server.

| File | Tests | Current code | With `fix.patch` |
|---|---|---|---|
| `repro/test_webhook_ratelimit.py`: the bugs. Each test states the correct behavior. | 77 | all fail | all pass |
| `repro/test_webhook_guards.py`: behavior that works today and that a fix must keep. | 21 | all pass | all pass |
| `repro/test_webhook_fix.py`: more checks of the fix. | 20 | skipped | all pass |

The results are the same on Windows (Python 3.14) and Linux (Python 3.10). The 416 tests in `tests/` pass with `fix.patch`
too (Windows).

`test_webhook_fix.py` covers:

- The first request is cancelled or fails at each of six points: entering the reply, reading the body, leaving the reply,
  and the waits after a 429, a 5xx and a reset. In all 12 cases a later request gets through on time, and each request that
  got the lock releases it once.
- 8 threads create and drop 200 event loops at the same time. No loop and no dictionary entry is left over.
- The table of reset times keeps the latest time when two threads store one at the same moment, and drops passed ones.
- A finished call returns at once, also after the fifth 429.

The sync tests need `requests`, which is not part of the `voice` and `test` extras:

```
uv pip install -p .venv -e '.[voice,test]' requests
.venv/Scripts/python -m pytest -q specs/webhook-ratelimit/repro
```

## Configs

| Config | `Fixed` | Expected result | Distinct states |
|---|---|---|---|
| `WebhookRatelimit.cfg` | all fixes | no error | 304,824 |
| `Reentry.cfg` | all fixes, sync, 1 thread, 4 calls, 3 tries | no error | 26,514 |
| `AsWritten.cfg` | nothing | fails: `HarmlessResetsAreRetried` (the first one found) | about 100 |
| `LeakedLock.cfg` | all but `KeepDeadline`, async | fails: `EveryCallFinishes` | about 114,000 |
| `LeakedLockSync.cfg` | all but `KeepDeadline` and `SelfDeadlock`, sync | fails: `EveryCallFinishes` | about 6,500 |
| `LeakedLockState.cfg` | all but `KeepDeadline` | fails: `LockHasOwner` | about 760 |
| `ForgottenDelay.cfg` | all but `KeepDeadline`, async, 1 try | fails: `NoEarlySend` | about 2,500 |
| `RetryBeforeReset.cfg` | all but `KeepDeadline`, async, no cancellation | fails: `NoEarlySend` | about 2,100 |
| `StaleDelay.cfg` | all but `KeepDeadline`, no cancellation | fails: `NoStaleDelay` | about 670 |
| `LateInterrupt.cfg` | all but `KeepDeadline` | fails: `PromptInterrupt` | about 230 |
| `CrossLoopLock.cfg` | all but this one, async | fails: `EveryCallFinishes` | about 4,500 |
| `SelfDeadlock.cfg` | all but this one, sync | fails: `EveryCallFinishes` | about 4,000 |
| `FalsyResponse.cfg` | all but this one, sync | fails: `HonestResult` | about 7,400 |
| `Bad429Body.cfg` | all but this one | fails: `HonestResult` | about 550 |
| `OddErrorBody.cfg` | all but this one | fails: `HonestResult` | about 490 |
| `ResetErrno.cfg` | all but this one, async | fails: `HarmlessResetsAreRetried` | about 50 |
| `LimitHeaderLost.cfg` | all but this one, async | fails: `NoEarlySend` | about 1,100 |
| `LimitHeaderLostSync.cfg` | all but this one, sync | fails: `NoEarlySend` | about 760 |
| `EndlessDelay.cfg` | all but this one, async | fails: `EveryCallFinishes` | about 5,100 |
| `EndlessDelaySync.cfg` | all but this one, sync | fails: `HonestResult` | about 130 |
| `CarelessRetryAnyReset.cfg` | all, and every reset is retried | fails: `NoAddedDuplicates` | about 70 |
| `CarelessLastDeadline.cfg` | all, but the table keeps the last deadline, not the latest one | fails: `NoEarlySend` | about 8,700 |
| `CarelessPerLoopDeadline.cfg` | all, but the deadlines end with the event loop, async | fails: `NoEarlySend` | about 2,600 |
| `CarelessSleepOnExit.cfg` | all, and a call also waits for the limit when it ends | fails: `PromptInterrupt` | about 210 |
| `CarelessNoLock.cfg` | all, but without the lock, async | fails: `OneSenderPerLoop` | 14 |
| `CarelessLateDeadline.cfg` | all, but `retry_after` is stored after logging, sync | fails: `NoStaleDelay` | about 2,200 |
| `CarelessUnguardedLog.cfg` | all, without the logging flag, sync | fails: `NoLogRecursion` | about 7,800 |

A failing run stops at the first error, so its count changes a little from run to run. `LeakedLockSync.cfg` also leaves out
the `SelfDeadlock` fix, because the `RLock` hides the sync leak.

Run from this directory, with `tla2tools.jar` from the TLA+ project:

```
java -Xmx2500m -XX:+UseParallelGC -cp tla2tools.jar tlc2.TLC -workers 2 -config WebhookRatelimit.cfg WebhookRatelimit.tla
java -Xmx2500m -XX:+UseParallelGC -cp tla2tools.jar tlc2.TLC -workers 2 -config LeakedLock.cfg WebhookRatelimit.tla
```

Add `-coverage 1` to see how often each step was taken. In `WebhookRatelimit.cfg` every step is taken except three
that only the current code has: `StrayWake` (two event loops share a lock), and `ExitDelayDone` and `CancelExitDelay` (a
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

The fixed design also passes with larger sizes: 3 calls, 3 tries and 2 cancellations (778,982 distinct states), and
`Reentry.cfg` with 5 calls (82,726 distinct states).

## Assumptions that TLC does not check

- `asyncio.Lock`, `threading.RLock` and `WeakValueDictionary` work as documented.
- A dead lock leaves the weak dictionary at once. CPython does this by counting references.
- Every request ends at some point. aiohttp has a 5 minute default timeout. `requests` has **no** default timeout, so a
  silent server can hang a sync request.
- `reset_after` and `retry_after` are correct if they are finite numbers.
- The dictionary of event loops is used by several threads at once. This is safe under CPython's global lock, and each
  thread only adds its own loop. Python without the global lock is not tested.
- `time.monotonic()` runs at the same speed in all threads, and an update of the table of reset times is one step.
- Timers are exact. A timer may fire up to one tick of its clock early. The fixed code then looks at the clock again and
  waits for the rest.
- One request of the model may be two on the wire: aiohttp itself repeats a GET or DELETE once after a reset.

## Known limits

These are real, but the fix would cost more than it gives.

- **An async request that sends to its own webhook from inside itself hangs, with or without the fixes.** The trace callbacks
  of an `aiohttp` session are awaited in the middle of the request. If one of them awaits a request to the same webhook, the
  inner request waits for the lock, and the outer one waits for the inner one. Every later request to that webhook hangs
  too. For `on_request_start`, `on_request_end` and `on_response_chunk_received`, the timeout of the session does not end
  this. For `on_request_headers_sent` and the two `on_connection_create` callbacks it does. Cancelling the outer request
  always does, for example with `asyncio.wait_for`. `asyncio` has no re-entrant lock, and writing one is not a small fix.
  **The model does not cover this:** its calls from inside another call are sync only. Send from such a callback with
  `asyncio.create_task` and don't wait for the task.
- **A finite but absurd time is taken at its word.** After `retry_after: 1e12` every request to that webhook waits that
  long, until the program restarts.
- **`CommandSyncFailure` still expects the documented shape** of `errors`. `CommandTree.sync` raises it only for error code
  50035.
- **An event loop must allow weak references and be hashable.** The `CrossLoopLock` fix needs both. Every subclass of
  `asyncio.AbstractEventLoop` allows weak references, and is hashable unless it defines `__eq__` without `__hash__`. The
  loops of `asyncio`, `uvloop`, `winloop` and `rloop` work.
- **Sync code never retries a connection reset** (sync 225). `requests` puts the real error two levels deep inside its own,
  so `e.errno` is `None` and the check never matches. The caller gets `requests.ConnectionError` at once, also for a GET.
  Nothing hangs and nothing is sent twice.
- **A signal handler that sends to the webhook just before the outer request starts to sleep** makes the outer one wait
  longer than needed. The window is between working out the delay and calling `time.sleep`. It never sends early.
- **There is no order between threads.** When the limit resets, any waiting thread may send first. A thread can lose this race
  more than once while others keep sending.

## Looked like bugs, but aren't

- **Threads don't share the sync lock.** The adapter is thread-local on purpose (commits a6f7213c and 658b61d4). The cost:
  threads that send to one webhook get 429s together. A shared lock would be worse. A response hook that starts a thread,
  sends to the same webhook from it and waits for it works today, and would hang. A guard test keeps this. The proposed
  design shares only the reset times.
- **Two async tasks creating two locks.** There is no `await` between lookup, creation and taking a free lock, so one loop
  can't do it.
- **The weak dictionary dropping a lock in use.** Every request that holds or waits for the lock keeps it alive.
- **Sleeping after the last failed try.** It wastes up to 9 seconds after a 5xx, but `discord/http.py` does the same.
- **A 429 without a `Via` header is not retried.** This is on purpose: it means a Cloudflare ban.
- **One lock for all routes of a webhook.** Discord counts them separately, so this can be slower than needed. It is safe.
- **One `asyncio.run()` per message.** Today each call holds its loop open until the limit resets, so the next loop needs no
  memory of it. Guard tests keep this working.
- **`ValueError` from `time.sleep` with a negative delay (sync).** It needs a reply with "0 requests left" but no
  `X-Ratelimit-Reset-After`. Discord documents that it always sends both. The new design covers it.

## Left out

- Ctrl-C between two bytecodes, for example right after `acquire()` and before the `with` body. Python code can't fully
  prevent this. Ctrl-C during a call that was made from inside another call is left out too. So is a
  signal handler that sends to a webhook in the middle of an update of the table of reset times.
- A response hook that sends through the session it is attached to, every time. It never ends, with or without discord.py.
  The same is true for a handler that sends `DEBUG` records, because each request logs one.
- Two threads with event loops that create the lock for a webhook at the same instant. The `CrossLoopLock` fix covers it.
- A 429 whose headers don't say "0 requests left" and whose body is lost, such as a global limit. The limit is then
  not stored.
- A body that is labeled JSON but is not valid JSON. It raises `JSONDecodeError` for any status. The async code shares this
  with `discord/http.py`.
- Two processes that send to one webhook. They share nothing, today and with the fixes.
- Discord's global rate limit across webhooks, and the bot's REST limiter in `discord/http.py`.
- `ServerDisconnectedError` from aiohttp (a clean close). The code does not treat it as a reset.
