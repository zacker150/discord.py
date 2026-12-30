# HTTP rate limiting

A TLA+ model of how discord.py keeps its REST requests within Discord's rate limits. TLA+ is a language for describing a
system as states and steps. TLC is a program that tries every possible order of those steps and reports any order that
breaks a rule.

The code is the class `Ratelimit` and the method `HTTPClient.request`, both in `discord/http.py`. Every REST call of a bot
goes through them. Webhooks have their own limiter, see `specs/webhook-ratelimit` on the branch `tla/webhook-ratelimit`.

Result: 17 bugs. Each one is reproduced against the real code. Two can make requests wait forever. The proposed design
passes every check. `fix.patch` holds the proposed fixes. It is not applied to `discord/`, and it needs the helpers of the
webhook patch (see [Fixes](#fixes)).

## How the code works

- Discord counts requests in **buckets**. A bucket allows some number of requests (*tokens*) per time window. Each reply
  says how many tokens are left and when the window ends.
- The bot has one `Ratelimit` object per bucket. A request takes a token first. If there is none, it waits in a queue.
- A reply also names the bucket (its *hash*). Until the first reply, the code uses the route's own name. Different routes
  can share a bucket. Each channel or guild (the *major parameter*) has its own.
- When a table of these objects reaches 256 entries, the code removes the ones that look unused.
- The last request of a window sleeps until the window ends and then wakes the queue.
- There is also a **global** limit for the whole bot. A request that hits it closes a *gate*, sleeps and opens it again.
- A request tries up to 5 times. It tries again after a 429 ("too many requests"), a 5xx and some connection resets.
- With `max_ratelimit_timeout`, a request that would wait longer than that raises `RateLimited`.

## What is modeled

`HttpRatelimit.tla` has one bucket, the requests that use it, and the global limit:

- up to 4 requests at the same time, and cancellation at every `await` that can suspend
- the queue, the `_sleeping` lock, the timers, the retries, `max_ratelimit_timeout`
- which window a reply is about, as far as the client can tell from Discord's rounded times
- a reply whose `X-RateLimit-Reset` is wrong, far too late
- replies in any order and arbitrarily late. The headers and the body arrive in separate steps
- lost replies, 5xx, connection resets, 429s for limits that the headers don't name, and times that aren't finite numbers
- time, in ticks. A window is 2 ticks. A tick passes only when no task can run

`HttpBuckets.tla` has the table of buckets: 2 routes that share a hash, 2 channels, 4 requests, removal of unused buckets. It
counts tokens and 429s too, but its windows have no length, and no reply is late.

The constant `Fixed` holds the names of the bugs to treat as fixed. `{}` is the code as it is. `Careless` holds mistakes
that a fix could make.

`Pointless` in the model compares the client with Discord's real state. The other checks of waiting use what the client
believes, so they can't notice that it believes something wrong.

## Properties

| Property | In plain words | Kind |
|---|---|---|
| `EveryRequestEnds` | Nobody waits forever. | liveness |
| `NoForeseeable429` | No request gets a 429 for its bucket if the client could know that from the replies it has seen. | safety |
| `NoIdleTokens` | Time never passes while a request waits and a token is free, or the window is over. | safety |
| `NoPointlessWait` | Time never passes while a request waits, if Discord has a free token and a reply has said so. | safety |
| `TokensAreReturned` | `outgoing` is exactly the number of requests that hold a token. None leaks. | safety |
| `NoSendDuringGlobal` | Nothing is sent while the client knows that the global limit is on. | safety |
| `CancelIsPrompt` | A cancelled request ends at once. | safety |
| `NoWaitBeyondMaximum` | Nobody waits for a window that is longer than `max_ratelimit_timeout`. | safety |
| `RefusedOnlyWhenEmpty` | `RateLimited` is raised in advance only if no token is left. | safety |
| `GlobalNeverRaises` | A global limit never raises `RateLimited`, as its documentation says. | safety |
| `HarmlessResetsAreRetried` | A GET or DELETE is retried after a connection reset while there are tries left. | safety |
| `NoAddedDuplicates` | No fix repeats a POST where today's code stops. | safety |
| `IdleBucketIsClean` | An unused bucket has an empty queue once its window is over, so it can be removed. | safety |
| `LockIsHeldBySleeper` | The `_sleeping` lock is held only by a request that sleeps on it. | safety |
| `RetryWaitsForItsWindow` | A retry never waits for a window that its reply says nothing about. | safety |
| `OneLimiter` | Requests that share a bucket use the same `Ratelimit` object, as soon as their routes know its hash. | safety |
| `No429OnceShared` | A shared bucket causes a 429 only while a request is on its way whose route doesn't know the hash yet. | safety |
| `FairQueue` | Whoever has waited longest is next, also after two queues became one. | safety |
| `NothingForgotten` | An object that is in use, or that knows about used tokens, stays in the table. | safety |

`TypeOK` in both modules only checks that the variables have sensible values.

The code tolerates 429s that it can't foresee, and so does `NoForeseeable429`. It makes an exception (the variable
`excused`) once Discord has counted a request whose headers never reached the client, or once a request is retried although
its first try was counted. `NoPointlessWait` allows for tokens that the client holds back for requests whose outcome it
doesn't know yet (`kept`). After a wrong time, `NoForeseeable429` makes an exception until a later reply is right and the next
window begins (`misled`). `No429OnceShared` also allows for a request that was given up before its route knew the hash.

`NoAddedDuplicates`, `TokensAreReturned`, `LockIsHeldBySleeper` and `FairQueue` hold today. The `Careless` configs show that they can
fail.

**Fairness** is what the model assumes will happen sooner or later: the event loop runs what is due, time passes, and each
request that was sent gets a reply or an error. The model does *not* assume that a request starts, fails or is cancelled.

## Bugs

Lines are in `discord/http.py`.

| Name | What goes wrong | Lines | Trigger | Breaks | Severity |
|---|---|---|---|---|---|
| `GlobalCancel` | The gate never opens again. Every later request of the bot waits forever. | 755-763 | A request hits the global limit and is cancelled or times out while it sleeps. | `EveryRequestEnds` | high |
| `EndlessDelay` | The request waits forever, and with a global limit every later one does too. Or the caller gets a `KeyError`, `TypeError` or `ValueError`, even for a message that was delivered. | 411-417, 732, 757 | `retry_after` or a reset header is infinity, NaN, text or missing. | `EveryRequestEnds` | low: needs an odd reply |
| `SleeperOwnsReset` | Requests wait for a second window although tokens are free. | 442-450, 473-479, 498-500 | The request that sleeps until the window ends is cancelled. Or a request fails late in the window: it then sleeps for the full length, not for the rest. | `NoIdleTokens` | medium |
| `CancelSleeps` | A cancelled request sleeps until the window ends. `asyncio.wait_for(..., 3)` took 603 s. A delivered message can also look like a timeout, because the call returns only after the sleep. | 493-500 | Cancellation or timeout of a request that took the last token. | `CancelIsPrompt` | medium |
| `TokensRefused` | `RateLimited` is raised although tokens are left. In a bucket of 5 per 600 s only the first request works. | 464-468 | `max_ratelimit_timeout` and a longer window. | `RefusedOnlyWhenEmpty` | medium |
| `TimeoutIgnored` | Waiting requests get an exception that nobody looks at, and the window is reset early. All of them are sent and get a 429. | 442-450, 471-479 | The same, with an empty bucket. | `NoForeseeable429` | medium |
| `GlobalIgnored` | Requests that wait for a token, and retries, are sent while the global limit is on. | 642-644 | The global limit is hit while other requests wait. | `NoSendDuringGlobal` | medium |
| `GlobalRaises` | A global limit raises `RateLimited`, although the documentation says it doesn't. The gate stays open, so the others go on sending. | 732-740 | `max_ratelimit_timeout`, and a longer global limit. | `GlobalNeverRaises` | medium |
| `InFlight` | Too many requests are sent. `update` forgets the requests that are still on their way. | 404-408, 495 | Many requests at once, and one more while their replies arrive. | `NoForeseeable429` | medium |
| `DiscoveryLost` | A channel's `Ratelimit` object is replaced by a new one that knows nothing. | 604-612, 693-697 | Two channels use a route for the first time. The other channel's reply arrives first. | `OneLimiter` | medium |
| `SharedBucketReplaced` | A `Ratelimit` object that is in use is replaced, and the requests that share a bucket go on with several objects. With 12 calls on each of 3 routes at once, calls fail after five 429s. | 697 | A route finds out that it shares a bucket with another route. | `No429OnceShared` | medium |
| `GlobalOverlap` | The gate opens too early. | 755-763 | Two requests are told different ends of the global limit. | `NoSendDuringGlobal` | low |
| `LimitHeaderLost` | The next requests get a 429, or a retry goes out too early. | 666, 700, 757 | The body of a reply never arrives. Or a 429 says "0 left" in its headers: the code skips them. | `NoForeseeable429` | low |
| `RetryBeforeReset` | The retry gets a 429 and wastes a try. | 770 | A 5xx that says "0 left". | `NoForeseeable429` | low |
| `StaleReset` | The current window ends too early, and too many requests are sent. | 419 | A reply from the last window arrives late. | `NoForeseeable429` | low |
| `EvictsLive` | An empty bucket is forgotten, and the next request gets a 429. | 455-457 | 256 buckets, and a window of more than 300 s. Renaming a channel is limited to 2 per 600 s. | `NothingForgotten` | low |
| `ResetErrno` | A connection reset isn't retried, although a retry does no harm. | 786 | A reset during a GET or DELETE on Linux (errno 104). The code knows only 54 and 10054. | `HarmlessResetsAreRetried` | low |

A second effect of `SleeperOwnsReset`: if the last waiting request is cancelled too, its entry stays in the queue, and the
bucket is never removed from the table. That is a small memory leak. `AsWrittenLeak.cfg` shows it.

A second effect of `GlobalIgnored`: a request that waits at the gate isn't counted by its bucket yet, so the bucket can be
removed. `EvictsWaiting.cfg` shows it.

Without a global limit and without infinite times nobody waits forever in the code as it is, only too long
(`AsWrittenNoGlobal.cfg`). The 30 s timeout in `acquire` takes care of that.

## Fixes

The model contains exactly these changes. `fix.patch` has them all: 258 lines added and 142 removed. It changes only
`discord/http.py`.

**`fix.patch` depends on the webhook patch**: `specs/webhook-ratelimit/fix.patch` at commit b6275b8a on the branch
`tla/webhook-ratelimit`. Apply that one first.

| Needed from the webhook patch | Used by |
|---|---|
| `utils._parse_ratelimit_header` that returns 0 for an unusable time | `EndlessDelay` (headers) |
| `utils._parse_retry_after` | `EndlessDelay` (body) |
| `HTTPException` that accepts a null `message` | nothing here, but the same error reaches callers of `HTTPClient.request` |

The other fixes don't depend on it.

| Name | Smallest fix |
|---|---|
| `GlobalCancel`, `GlobalOverlap` | Remember the time when the global limit ends, instead of a gate that a request has to open. The latest end that any reply named counts. Each request sleeps until then and looks again. |
| `GlobalIgnored` | Check the global limit before every try, with the token in hand, instead of once before the bucket. |
| `GlobalRaises` | Skip the maximum for a global 429. |
| `SleeperOwnsReset` | `update` arms one loop timer for the end of the window. It resets the bucket and wakes the queue. The `_sleeping` lock, `_refresh` and the 30 s timeout go away. |
| `CancelSleeps` | Don't sleep in `__aexit__`. With the timer nobody needs that sleep: the next request waits in `acquire`. |
| `TokensRefused` | Check the maximum only if no token is left. |
| `TimeoutIgnored` | Don't reset the window. If it is too long to wait for, wake everybody: whoever finds no token raises `RateLimited`. The length of the window counts, not whether a token is left right now. |
| `InFlight` | Never raise the own count because of a header: `min(header, remaining + new limit - old limit)`. In a new window the own count starts at `limit - outgoing`. |
| `StaleReset` | Tell the windows apart, see below. Without the headers for that, a reply can only move the end to a later time, unless its request was sent after everything that the client knows. |
| `LimitHeaderLost` | Use the headers before reading the body. Use those of a 429 too if they say "0 left". After such a 429, wait for the later of `retry_after` and the reset. |
| `RetryBeforeReset` | After a 5xx that says "0 left", wait for the longer of the backoff and the end of the window that this reply is about. If that is over the maximum, raise `RateLimited`. |
| `EndlessDelay` | A 429 whose `retry_after` isn't a finite number raises `HTTPException`. A reset header without a usable time is ignored. Finite numbers have no upper limit. |
| `ResetErrno` | Keep today's check. Also retry if the method is GET or DELETE, and the error or its direct cause is a `ConnectionResetError`. A POST is never repeated more often than today. |
| `DiscoveryLost` | When a route learns its hash, the objects of all its channels move to the new keys. |
| `SharedBucketReplaced` | The object that is already there stays, and the other one becomes the same: `merge_into` adds up the requests on their way, joins the queues by waiting time, and lets both objects use one state. |
| `EvictsLive` | Remove a bucket only if its window is over. |

### Which window is a reply about?

`InFlight` and `StaleReset` need the answer. Without it, tokens used in one window also count in the next one, and requests
wait for nothing. `X-RateLimit-Reset` minus `X-RateLimit-Reset-After` is the time on Discord's own clock when it answered.
The client keeps that time and the end of the last known window. It also keeps when it learned about them, on its own clock. A
request that was sent after that is **news**: Discord answered it later, so it can't be late, whatever its times say.

`Ratelimit._judge` compares, from the top:

| The reply | Meaning | What `update` does |
|---|---|---|
| has no usable times, or is the first one | unknown | The own count goes on. The later end counts, or that of the news. |
| isn't news, and names an end before the known window was seen | late | Nothing. |
| isn't news, and names no later end than the known one, but our timer has fired | late | Nothing. |
| anything else after our timer has fired | the next window | The own count starts again at `limit - outgoing`. |
| is news, but was made before the known one | one of the two is wrong | Like unknown. |
| was made at or after the known end | the next window | As above. |
| names another bucket hash and another end | another bucket | Like the next window. The last reply decides, as today. |
| anything else | the known window | The own count goes on. |

- **The end of a window.** A reply that took long makes the window look longer than it is, never shorter. So among the replies
  of one window the fastest one sets the end.
- **A wrong time** in one reply can't mislead the client for good, because news replaces it. Two replies of one window can also
  name different ends. If they differ by more than the request took, one is wrong. Then the client takes the earlier end, and
  sends a single request there, like for a new bucket. That costs at most one 429. To wait for the later end could take years.
- **Rounded times.** A window that begins just when the last one ends can seem to begin earlier. If our timer has fired, the
  later end shows that it is a new window, and `update` stores that it began at the end of the last one. If the timer hasn't
  fired, the client may hold back tokens for that one window. That is slower, but it causes no 429. The same is true for times
  in whole seconds.
- **The token of a late request.** When a window begins, the client keeps one token for each request that isn't finished,
  because Discord may count it in the new window. If the last reply of the request is late, Discord didn't, and the token is
  free again. The replies of this window can already say that fewer are left (`_left`). Then it isn't.
- **A retry** waits for the window that its own reply calls empty. After a late reply it waits only for the backoff.

### A second event loop

`Client.clear()` allows a client to be used again, also in another `asyncio.run()`. Today that fails for other reasons. The
branch `fix/gateway-client` makes it work, and then the same `HTTPClient` lives on in a new loop. So all times are on
`time.monotonic()`, which goes on across loops. On first use in a new loop, `get_ratelimit` replaces each `Ratelimit` by a
copy: it keeps the limit, the tokens and the end of the window, and has its own timer, an empty queue and no outgoing
requests. The end of the global limit is just a time, so it stays. **The model does not cover this**, `repro/test_reopen.py`
does. Those tests also pass with `fix/gateway-client` (5e1adaea) merged in, and its `http.py` changes apply cleanly.

### What users would notice

- A call returns as soon as its reply is there. Today the call that uses the last token returns only when the window ends.
  The next call waits instead. The number of requests per window stays the same.
- `asyncio.wait_for` and `task.cancel()` take effect at once.
- With `max_ratelimit_timeout`: all tokens of a long window can be used. After that `RateLimited` is raised at once, without
  a request. A global limit is waited for, however long it is.
- A 5xx or a 429 that says "0 left" is retried after the reset, which can be later than today.
- On Linux, a GET or DELETE is retried after a connection reset, up to 5 tries.
- An odd 429 raises `HTTPException` and not a `KeyError`, `TypeError` or `ValueError`.
- `Ratelimit` no longer has `reset_after`, `dirty`, `is_expired`, `_sleeping` and `_refresh`, and `HTTPClient` no longer has
  `_global_over`. All of these are internal.

### Tests of the fix

The tests run the real library code with a fake network and a fake clock.

| File | Tests | Current code | With both patches |
|---|---|---|---|
| `repro/test_repro.py`: the bugs. Each test states the correct behavior. | 44 | all fail | all pass |
| `repro/test_shared.py`: routes that share a bucket. | 10 | 9 fail | all pass |
| `repro/test_guards.py`: behavior that works today and that a fix must keep. | 17 | all pass | all pass |
| `repro/test_window.py`: which window is a reply about, and when does it end? | 70 | 40 fail | all pass |
| `repro/test_reopen.py`: a second event loop. | 6 | 5 fail | all pass |

`repro/mutate.py` removes or changes one piece of the patch at a time. Each of these 102 changes makes a test fail.

With both patches the 591 tests in `tests/` pass too. ruff 0.12 reports nothing, and pyright 1.1.394 reports 0 errors.

`repro/stress.py` sends random traffic on the fake clock, with lost requests, global limits, and `X-RateLimit-Reset` in
milliseconds, in whole seconds or missing. 1,500 runs each:

| | Current code, with timeouts | Fixed, with timeouts | Current code, no timeouts | Fixed, no timeouts |
|---|---|---|---|---|
| Runs that got stuck | 88 | 0 | 0 | 0 |
| Cancellations that came late | 33 | 0 | - | - |
| Buckets that couldn't be removed | 145 | 0 | 0 | 0 |
| 429s for a bucket | 1,208 | 41 | 720 | 0 |

A timeout cancels a request. If that happens in flight, its headers are lost. That explains the last 41.

`repro/stress.py waiting` compares how long requests wait: one bucket of 5 per 5 s, 60 requests in 60 s, 200 runs. Both versions
get the same requests and the same delays. The numbers are seconds, all 12,000 requests together:

| Network | Code | Until accepted by Discord | Until the calls return | 429s |
|---|---|---|---|---|
| fast | current | 21,236 | 29,900 | 561 |
| fast | fixed | 21,022 | 21,503 | 0 |
| replies overtake each other | current | 28,945, and 5 calls failed after five 429s | 47,937 | 3,015 |
| replies overtake each other | fixed | 23,651 | 33,204 | 0 |
| one of 5 replies takes 4 or 12 s | current | 44,635 | 74,182 | 1,056 |
| one of 5 replies takes 4 or 12 s | fixed | 58,499 | 77,516 | 0 |
| one of 4 requests takes 3 s | current | 35,647 | 45,114 | 1,595 |
| one of 4 requests takes 3 s | fixed | 38,592 | 38,832 | 0 |

With very slow replies, requests wait longer than today. The client keeps a token for each request whose window it doesn't know.
Today it sends instead, and gets the 429s.

```
uv pip install -p .venv -e '.[voice,test]'
.venv/Scripts/python -m pytest -q specs/http-ratelimit/repro
```

## Configs

| Config | Setup | Expected result | Distinct states |
|---|---|---|---|
| `HttpRatelimit.cfg` | all bugs fixed, 2 cancellations, 2 odd replies | no error | 8,652,904 (33 min) |
| `WrongReset.cfg` | all fixed, 5 requests, 1 wrong time, 1 odd reply | no error | 4,186,448 (41 min) |
| `FixedGlobal.cfg` | all fixed, 2 global limits | no error | 8,167,097 (27 min) |
| `NoResetHeader.cfg` | all fixed, but the client can never tell two windows apart | no error, but `NoPointlessWait` is left out | 1,354,082 (5 min) |
| `FixedTimeout.cfg` | all fixed, with `max_ratelimit_timeout` | no error | 955,125 |
| `FixedLive.cfg` | all fixed, 3 requests, `EveryRequestEnds` | no error | 3,491,953 (98 min) |
| `AsWrittenNoGlobal.cfg` | only `EndlessDelay` fixed, no global limit, `EveryRequestEnds` | no error | 1,187,994 (31 min) |
| `AsWritten.cfg` | nothing fixed | fails: `HarmlessResetsAreRetried` (the first one found) | 158 |
| `AsWrittenHang.cfg` | nothing fixed | fails: `EveryRequestEnds` | 4,251 |
| `AsWrittenMaximum.cfg` | nothing fixed, with `max_ratelimit_timeout` | fails: `NoWaitBeyondMaximum` | 3,746 |
| `GlobalCancel.cfg` | all but this one | fails: `EveryRequestEnds` | 10,587 |
| `GlobalOverlap.cfg` | all but this one | fails: `NoSendDuringGlobal` | 3,083 |
| `GlobalIgnored.cfg` | all but this one | fails: `NoSendDuringGlobal` | 4,924 |
| `GlobalRaises.cfg` | all but this one | fails: `GlobalNeverRaises` | 173 |
| `TimeoutIgnored.cfg` | all but this one | fails: `NoForeseeable429` | 1,124 |
| `TokensRefused.cfg` | all but this one | fails: `RefusedOnlyWhenEmpty` | 73 |
| `InFlight.cfg` | all but this one | fails: `NoForeseeable429` | 557 |
| `StaleReset.cfg` | all but this one | fails: `NoForeseeable429` | 2,951 |
| `SleeperOwnsReset.cfg` | all but this one | fails: `NoIdleTokens` | 2,544 |
| `CancelSleeps.cfg` | all but this one | fails: `CancelIsPrompt` | 118 |
| `LimitHeaderLost.cfg` | all but this one | fails: `NoForeseeable429` | 827 |
| `RetryBeforeReset.cfg` | all but this one | fails: `NoForeseeable429` | 10,737 |
| `EndlessDelay.cfg` | all but this one | fails: `EveryRequestEnds` | 238 |
| `ResetErrno.cfg` | all but this one | fails: `HarmlessResetsAreRetried` | 246 |
| `AsWrittenLeak.cfg` | nothing fixed | fails: `IdleBucketIsClean` | 1,804 |
| `CarelessOneLongWindow.cfg` | all fixed, but replies of different windows are not told apart | fails: `NoPointlessWait` | 490 |
| `CarelessRoundedIsLate.cfg` | all fixed, but the first reply of a window that begins just when the last one ends is ignored | fails: `NoForeseeable429` | 2,746 |
| `CarelessWakeJudgesDelay.cfg` | all fixed, but `_wake` looks at the wait and not at the window | fails: `NoWaitBeyondMaximum` | 5,411 |
| `CarelessTrustForGood.cfg` | all fixed, 1 token per window, but a wrong time is believed although later replies contradict it | fails: `NoForeseeable429` | 1,047 |
| `CarelessKeepLateToken.cfg` | all fixed, but the token of a late request is kept until the window ends | fails: `NoPointlessWait` | 2,346 |
| `CarelessEdgeForgotten.cfg` | all fixed, but a late reply passes for one of a window whose rounded times begin too early | fails: `NoPointlessWait` | 25,240 |
| `CarelessRetryAnyWindow.cfg` | all fixed, but a retry waits whenever the bucket is empty | fails: `RetryWaitsForItsWindow` | 8,498 |
| `CarelessRetryAnyReset.cfg` | all fixed, but every reset connection is retried | fails: `NoAddedDuplicates` | 187 |
| `CarelessKeepToken.cfg` | all fixed, but a cancelled request keeps its token | fails: `TokensAreReturned` | 26 |
| `CarelessKeepLock.cfg` | nothing fixed, and a cancelled request keeps the lock | fails: `LockIsHeldBySleeper` | 357 |

These use `HttpBuckets.tla`:

| Config | Setup | Expected result | Distinct states |
|---|---|---|---|
| `HttpBuckets.cfg` | all fixed | no error | 1,076,923 (8 min) |
| `OneBucket.cfg` | all fixed, 5 requests, 1 channel | no error | 101,159 |
| `BucketsAsWritten.cfg` | nothing fixed | fails: `NothingForgotten` | 380 |
| `DiscoveryLost.cfg` | all but this one | fails: `OneLimiter` | 886 |
| `SharedBucketReplaced.cfg` | all but this one | fails: `No429OnceShared` | 2,530 |
| `EvictsLive.cfg` | all but this one | fails: `NothingForgotten` | 418 |
| `EvictsWaiting.cfg` | all but `GlobalIgnored` | fails: `OneLimiter` | 22,592 |
| `CarelessKeepDuplicate.cfg` | all fixed, but whoever uses a second object finishes there | fails: `No429OnceShared` | 2,814 |
| `CarelessForgetInFlight.cfg` | all fixed, but a merge forgets the requests on their way | fails: `No429OnceShared` | 14,557 |
| `CarelessMoveToTheEnd.cfg` | all fixed, but a merge puts one queue behind the other | fails: `FairQueue` | 2,582 |

A failing run stops at the first error, so its count changes a little from run to run. The
times are from a busy machine, with 4 workers for each run.

Run from this directory, with `tla2tools.jar` from the TLA+ project:

```
java -Xmx2500m -XX:+UseParallelGC -cp tla2tools.jar tlc2.TLC -workers 2 -config HttpRatelimit.cfg HttpRatelimit.tla
java -Xmx2500m -XX:+UseParallelGC -cp tla2tools.jar tlc2.TLC -workers 2 -config HttpBuckets.cfg HttpBuckets.tla
```

Add `-coverage 1` to see how often each step was taken. Some steps exist only in one of the two designs:

- `WaitTimeout`, `GetLock` and `SleepDone` belong to the code as it is. `AsWrittenNoGlobal.cfg` takes them.
- `WindowTimer` belongs to the proposed design. `FixedGlobal.cfg` takes it.
- `Wrong` is a reply with a wrong time. `WrongReset.cfg` and `CarelessTrustForGood.cfg` take it.
- `PassGate` in `HttpBuckets.tla` is a wait that the `GlobalIgnored` fix removes. Only configs that must fail take it.

Every other step is taken in both designs.

### Why these sizes are enough

- 2 tokens per window is the smallest number where one can be used while another is free.
- 4 requests give one that is answered, one that is late, one that waits and one that arrives later. Every bug shows up with
  4 requests or fewer.
- 2 tries give a first and a last one. The code treats all tries before the last one alike, except for the backoff time.
- 4 requests in `HttpBuckets.tla` can create a bucket, wait with it, push it out and use it again.

The proposed design also passes with other sizes: 5 requests and 1 cancellation (177,410 distinct states), 3 ticks per window,
3 tries and 2 odd replies (3 requests, 3,634,004), and 2 cancellations with 2 global limits (3 requests, 251,853).

## Assumptions that TLC does not check

- Code between two `await`s takes no time compared with a window.
- `asyncio.Lock`, futures and loop timers work as documented. A timer may fire one tick of the loop's clock early.
- A request that is cancelled reaches Discord before the cancellation or not at all.
- Every request ends at some point. aiohttp has a 5 minute default timeout.
- Token counts in replies are correct. So are finite times, except for the one wrong `X-RateLimit-Reset` in `WrongReset.cfg`.
  Wrong values of `X-RateLimit-Reset-After` or of both, and the single request that asks when two ends differ, are covered by
  `repro/test_window.py` only.
- When several requests are due, the event loop runs them all soon. Requests can overtake each other then: a new request may
  take the token that a waiting one was just woken for. With an endless stream of new requests a waiting one has no
  guarantee. This is the same today.

## Known limits

These are real, but the fix would cost more than it gives.

- **A request made from inside a request can hang, with or without the fixes.** The callbacks of `Client(http_trace=...)` are
  awaited in the middle of a request. If one of them awaits a request to the same bucket, the inner one can need the token
  that the outer one holds. This always happens on the first use of a route, when only one token is known. Measured with a
  real local server for `on_request_start` and `on_request_end` (`repro/reentry.py`): it hangs until the outer request is cancelled, and the
  bucket works again after that. Once the limit is known, it works while tokens are free. **The model does not cover this.**
  Send from such a callback with `asyncio.create_task`, and don't wait for the task. Logging handlers are not affected: they
  can't await.
- **Several routes that share a bucket can get 429s until they know its hash.** Each starts with its own `Ratelimit` object, and
  Discord names the hash only in the first reply. These requests are retried, and count on the shared object from then on.
- **A request that is cancelled in flight can cause a 429 later.** Its headers never arrive. If Discord counted it in a
  window that no other reply has named yet, the client doesn't know that this window has one token less. Today's code does
  the same.
- **A retry isn't counted as another request.** If tokens are left and the first try was counted, one 429 can follow.
- **The client holds back a token for each unfinished request when a window begins.** It is free again only when the reply
  arrives and turns out to be late. With very slow replies this takes longer than today, see [Tests of the fix](#tests-of-the-fix).
- **Without `X-RateLimit-Reset` a late reply can make the client wait for up to one window longer than needed.** Nothing
  else in the headers says which window it is about.
- **A finite but absurd time is taken at its word if nothing contradicts it.** After `retry_after: 1e12` the request waits that
  long. If the last reply of a window says "0 left, resets in a year", then no other reply comes that could correct it. Today's
  code does the same.
- **If `X-RateLimit-Reset-After` is often too short, there are more 429s than today.** The earliest end counts. With random
  errors of up to 300 ms there were 1,771 instead of 1,095 in 2,400 calls. None of the calls failed.

## Looked like bugs, but aren't

- **A route that changes back and forth between two buckets.** A comment in the code says that 429s are unavoidable then. With
  the fix there are fewer, but requests wait up to half as long again as today. If only the hash changes and the window stays the
  same, then the fix keeps counting, and there are none.
- **A 429 with tokens left doesn't stop other requests.** It is about a hidden limit of that request. This stays.
- **A 429 without a `Via` header is not retried.** On purpose: it means a Cloudflare ban.
- **POST is retried after a 5xx, and after errno 54 and 10054.** That can post a message twice, but it is a decision of the
  library. The fix changes nothing here.
- **Sleeping after the last failed try.** It wastes up to 9 seconds after a 5xx. The fix adds no longer sleep there.
- **`_wake` wakes one request even for a count of 0.** That one finds no token and waits again.

## Left out

- The files and forms that a request sends, `get_from_cdn`, and the login.
- `X-Ratelimit-Limit` or `X-Ratelimit-Remaining` that aren't whole numbers. They raise `ValueError`, as today.
- A limit of 0. The bucket could never send anything.
- A body that is labeled JSON but isn't. It raises `JSONDecodeError`, as today.
- A global 429 whose body never arrives. The global limit is then not known.
- Requests of other programs that use the same bot token.
- `ServerDisconnectedError` from aiohttp (a clean close). The code does not treat it as a reset.
