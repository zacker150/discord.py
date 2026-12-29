# Webhook rate limiting

A TLA+ model of how discord.py sends requests to one webhook. TLA+ is a language for describing a system as states and
steps. TLC is a program that tries every possible order of those steps and reports any order that breaks a rule.

The code is in two files that are almost copies of each other:

- **async**: `AsyncDeferredLock` and `AsyncWebhookAdapter.request` in `discord/webhook/async_.py`. `Webhook` uses it, and
  so does every interaction response.
- **sync**: `DeferredLock` and `WebhookAdapter.request` in `discord/webhook/sync.py`. `SyncWebhook` uses it.

Result: 12 bugs. Each one is reproduced against the real code. Three can hang a program forever. The proposed design
passes every check.

## How the code works

1. A request looks up a lock for its webhook, by id and token. The lookup table is a weak dictionary: an entry vanishes
   once nobody uses the lock.
2. It takes the lock, so requests to one webhook go out one at a time.
3. It tries up to 5 times. It tries again after a 5xx status, a 429 ("too many requests") or a connection reset, and
   sleeps before each new try. It keeps the lock while it sleeps.
4. A reply can say "0 requests left, resets in N seconds". The request then sleeps N seconds before it releases the lock.
   This is the *deferred delay*.

## What is modeled

- Up to 3 calls to one webhook, on 1 or 2 *hosts*. A host is an event loop (async) or an OS thread (sync).
- The weak dictionary: which locks are still alive, who can find them, and two threads creating a lock at the same time.
- Every kind of reply, with and without "0 requests left", and every kind of network failure.
- Cancellation or a timeout at every `await` that can suspend (async). `KeyboardInterrupt` in the main thread, while it
  waits for the lock, for the reply or in a sleep (sync).
- A logging handler that sends warnings to the same webhook (sync).
- `asyncio.Lock` as it works in CPython: first in, first out, tied to one loop, and unable to wake another thread's loop.

Time is not a number. A wait for a rate limit ends when the step `WindowResets` happens.

The constant `Fixed` holds the names of the bugs to treat as fixed. `{}` is the code as it is.

## Properties

| Property | In plain words | Kind |
|---|---|---|
| `EveryCallFinishes` | Every request that starts also ends. Nobody waits forever. | liveness |
| `LockHasOwner` | If a lock is taken and can still be found, somebody will release it. | safety |
| `OneSenderAtATime` | Two requests to one webhook never run at the same time, unless they are on different event loops. | safety |
| `NoEarlySend` | No request goes out while the sender's side knows that the limit has not reset. | safety |
| `NoStaleDelay` | A deferred delay starts only if the limit has not reset yet. | safety |
| `HonestResult` | The caller gets data or a documented error, never an internal `TypeError` or `RuntimeError`. | safety |
| `ResetsAreRetried` | A connection reset reaches the caller only after the last try. | safety |

`NoEarlySend` has one exception. After Ctrl-C interrupts a sync wait, the next request may go out early. It gets a 429 and
waits then.

Each property fails on the code as it is (checked one at a time with `Fixed = {}`).

**Fairness** is what the model assumes will happen sooner or later: the code takes its next step, each request gets a reply
or an error, timers fire, and the limit resets. The model does *not* assume that a new call starts, that a cancellation
arrives, that a logging handler sends anything, or that another thread's event loop happens to wake up.

## Bugs

"async" lines are in `discord/webhook/async_.py`, "sync" lines in `discord/webhook/sync.py`.

| Name | What goes wrong | Where | Trigger | Breaks | Severity |
|---|---|---|---|---|---|
| `LeakedLock` | The lock is never released, so later requests to that webhook wait forever. | async 121-123, sync 106-108 | A timeout, cancellation or Ctrl-C during the deferred delay. Another request must be waiting, or the exception must still be alive, as in an `except` block that sends again. | `EveryCallFinishes`, `LockHasOwner` | high |
| `CrossLoopLock` | All event loops in the process share one `asyncio.Lock`. The second loop is never woken, or gets `RuntimeError: ... is bound to a different event loop`. | async 146-152, 662 | Two threads, each with its own loop, session and `Webhook`, send to one webhook at the same time. | `EveryCallFinishes`, `HonestResult` | high |
| `LogUnderLock` | The thread waits for a lock that it holds itself. | sync 209 | A logging handler sends warnings through the same `SyncWebhook`, and a 429 arrives. The warning is logged while the lock is held. | `EveryCallFinishes` | high |
| `FalsyResponse` | After 5 failed tries the caller gets `RuntimeError('Unreachable code in HTTP handling.')` and not `DiscordServerError` or `HTTPException`. `except HTTPException` misses it. | sync 230 | Five 5xx or 429 replies. `requests.Response` counts as false for any 4xx or 5xx status. | `HonestResult` | medium |
| `ResetErrno` | A connection reset is not retried. | async 229, sync 225 | Any reset on Linux (errno 104) or on Windows' default event loop (errno 22). The code knows only 54 and 10054. | `ResetsAreRetried` | medium |
| `ResetWrapped` | A connection reset is never retried, on any platform. | sync 225 | Any reset. `requests` wraps the error, so its `errno` is `None`. | `ResetsAreRetried` | medium |
| `PerThreadLocks` | Threads don't share the lock. Many threads get 429s together, use up their 5 tries and lose messages. | sync 386-396 | Several threads send to one webhook. In the test, 20 threads and 2 requests per window lose messages. | `NoEarlySend`, `OneSenderAtATime` | medium |
| `Text429` | The caller gets a `TypeError`. | async 208, sync 204 | A 429 with a `Via` header whose body is not JSON, such as an HTML page from a proxy. `discord/http.py` has the missing check. | `HonestResult` | medium |
| `ForgottenDelay` | The next request goes out before the limit resets. | async 214, and 122 once `LeakedLock` is fixed | The request that was told to wait is cancelled. | `NoEarlySend` | low |
| `RetryBeforeReset` | The retry goes out before the limit resets, and wastes a try. | async 218, sync 214 | A 5xx reply that also says "0 requests left". | `NoEarlySend` | low |
| `StaleDelay` | The caller waits for a reset that has already passed. | async 121, sync 106 | A 5xx reply that says "0 requests left", then a good reply. The full delay is counted again from the end. | `NoStaleDelay` | low |
| `HeadersAfterBody` | "0 requests left" is ignored. | async 192-202 | A timeout or broken connection after the headers but before the end of the body. | `NoEarlySend` | low |

Two effects of the deferred delay go away with the same fixes:

- `asyncio.wait_for(webhook.send(...), 5)` can time out although the message was delivered, because `send` returns only
  after the delay. A caller that sends again posts the message twice.
- A cancelled request can take the whole delay to stop.

### Smallest fixes

The model contains exactly these changes.

| Name | Fix |
|---|---|
| `LeakedLock` | `try: sleep` / `finally: self.lock.release()`. |
| `ForgottenDelay` | async: don't sleep in `__aexit__`. Call `loop.call_later(rest, self.lock.release)` and return. The timer can't be cancelled with the task, and it keeps the lock alive. Also call `lock.delay_by(retry_after)` on a 429. In async code this also fixes `LeakedLock`. |
| `StaleDelay` | Store the time of the reset, not the length of the delay. Wait only for what is left. |
| `RetryBeforeReset` | Sleep for the longer of the backoff and the rest of the delay. |
| `HeadersAfterBody` | Handle the rate limit headers before reading the body. |
| `Text429` | `if not response.headers.get('Via') or not isinstance(data, dict): raise HTTPException(...)`. |
| `FalsyResponse` | `if response is not None:`. |
| `ResetErrno`, `ResetWrapped` | One helper that looks for a `ConnectionResetError` or errno 54, 104 or 10054 in the exception and its causes. |
| `CrossLoopLock` | Add the running loop to the dictionary key. |
| `PerThreadLocks` | One adapter for the process, with a small `threading.Lock` around "find or create the lock". |
| `LogUnderLock` | Log the 429 warning after the lock is released. |

`UnguardedCreation.cfg` shows why `PerThreadLocks` needs the small lock: without it, two threads can create two locks for
one webhook.

### Reproductions

`repro/test_webhook_ratelimit.py` has 19 tests. They use the real library code with a fake network, a fake clock or a local
server. Each test states the correct behavior, so on the current code all 19 fail.

```
.venv/Scripts/python -m pytest -q specs/webhook-ratelimit/repro
```

With all the fixes above applied together, all 19 pass.

## Configs

| Config | `Fixed` | Expected result | Distinct states |
|---|---|---|---|
| `WebhookRatelimit.cfg` | all bugs | no error | 75,018 |
| `AsWritten.cfg` | nothing | fails: `HonestResult` (the first one found) | about 130 |
| `LeakedLock.cfg` | all but `LeakedLock` and `ForgottenDelay`, async | fails: `EveryCallFinishes` | about 75,000 |
| `LeakedLockSync.cfg` | all but `LeakedLock`, sync | fails: `LockHasOwner` | about 230 |
| `ForgottenDelay.cfg` | all but this one, async | fails: `NoEarlySend` | about 3,600 |
| `RetryBeforeReset.cfg` | all but this one | fails: `NoEarlySend` | about 1,100 |
| `StaleDelay.cfg` | all but this one | fails: `NoStaleDelay` | about 610 |
| `HeadersAfterBody.cfg` | all but this one, async | fails: `NoEarlySend` | about 1,800 |
| `Text429.cfg` | all but this one | fails: `HonestResult` | about 330 |
| `FalsyResponse.cfg` | all but this one, sync | fails: `HonestResult` | about 760 |
| `ResetErrno.cfg` | all but this one | fails: `ResetsAreRetried` | about 150 |
| `ResetWrapped.cfg` | all but this one, sync | fails: `ResetsAreRetried` | about 70 |
| `CrossLoopLock.cfg` | all but this one, async | fails: `EveryCallFinishes` | about 230 |
| `PerThreadLocks.cfg` | all but this one, sync | fails: `NoEarlySend` | about 630 |
| `LogUnderLock.cfg` | all but this one, sync | fails: `EveryCallFinishes` | about 1,100 |
| `UnguardedCreation.cfg` | all, with a careless `PerThreadLocks` fix, sync | fails: `OneSenderAtATime` | about 250 |

A failing run stops at the first error, so its count changes a little from run to run. `LeakedLock.cfg` leaves out
`ForgottenDelay` too, because that fix hides the leak in async code.

Run from this directory, with `tla2tools.jar` from the TLA+ project:

```
java -Xmx2500m -XX:+UseParallelGC -cp tla2tools.jar tlc2.TLC -workers 4 -config WebhookRatelimit.cfg WebhookRatelimit.tla
java -Xmx2500m -XX:+UseParallelGC -cp tla2tools.jar tlc2.TLC -workers 4 -config LeakedLock.cfg WebhookRatelimit.tla
```

Add `-coverage 1` to see how often each step was taken. In `WebhookRatelimit.cfg` every step is taken except `StrayWake`,
which needs two event loops that share a lock. It exists only while `CrossLoopLock` is not fixed.

### Why these sizes are enough

The configs use 3 calls, 2 hosts, 2 tries and 1 cancellation.

- 3 calls give one that holds the lock, one that waits and one that arrives later.
- 2 tries give a first try and a last try. The code treats all tries before the last one alike.
- Calls on one host start in number order, and hosts are sorted. This drops only mirror images of the same run.

The fixed design also passes with larger sizes:

| Change | Distinct states |
|---|---|
| 3 tries | 171,107 |
| 3 cancellations | 80,974 |
| 2 calls, the real 5 tries, 2 cancellations | 53,515 |

## Assumptions that TLC does not check

- `asyncio.Lock`, `threading.Lock` and `WeakValueDictionary` work as documented.
- A dead lock leaves the weak dictionary at once. CPython does this by counting references.
- Every request ends at some point. aiohttp has a 5 minute default timeout. `requests` has **no** default timeout, so a
  silent server can hang a sync request.
- `reset_after` and `retry_after` are correct.

## Looked like bugs, but aren't

- **Two async tasks creating two locks.** There is no `await` between lookup and creation, so one loop can't do it.
- **The weak dictionary dropping a lock in use.** Every request that holds or waits for the lock keeps it alive.
- **Sleeping after the last failed try.** It wastes up to 9 seconds, but `discord/http.py` does the same, and the lock stays
  taken until the limit resets.
- **A 429 without a `Via` header is not retried.** This is on purpose: it means a Cloudflare ban.
- **One lock for all routes of a webhook.** Discord counts them separately, so this can be slower than needed. It is safe.
- **`ValueError` from `time.sleep` with a negative delay (sync).** It needs a reply with "0 requests left" but no
  `X-Ratelimit-Reset-After`. Discord documents that it always sends both. The `LeakedLock` and `StaleDelay` fixes cover it.

## Left out

- Ctrl-C between two bytecodes, for example right after `acquire()` and before the `with` body. Python code can't fully
  prevent this. Ctrl-C while a logging handler runs is left out too.
- A signal handler or `__del__` that sends to the webhook its thread is already sending to. It hangs like `LogUnderLock`,
  and the fix for that does not help.
- A handler that sends `DEBUG` records to the webhook. Each request logs one, so it would never end.
- Event loops still don't share limits with each other after the `CrossLoopLock` fix. Each one learns from its own replies.
- Discord's global rate limit across webhooks, and the bot's REST limiter in `discord/http.py`.
- `ServerDisconnectedError` from aiohttp (a clean close). The code does not treat it as a reset.
