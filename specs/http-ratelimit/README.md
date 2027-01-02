# HTTP rate limiting

A TLA+ model of how discord.py keeps its REST requests within Discord's rate limits. TLA+ is a language for describing a
system as states and steps. TLC is a program that tries every possible order of those steps and reports any order that
breaks a rule.

The code is the class `Ratelimit` and the method `HTTPClient.request`, both in `discord/http.py`. Every REST call of a bot
goes through them. Webhooks have their own limiter, see [specs/webhook-ratelimit](../webhook-ratelimit/README.md).

"Today", "the current code", "the code as it is" and all line numbers mean commit `2059fd74`. "The fix" and "the proposed design"
mean the fixes for all bugs together. The library here has them.

Result: 17 bugs. Each one is reproduced against the real code. Two can make requests wait forever. Today's
code also doesn't know that most buckets free their tokens one by one. The proposed design
passes every check of the models, and in no kind of traffic that was measured did more calls fail with it than today. With slow
replies some calls wait longer, see [Known limits](#known-limits). What the models leave out is listed under
[Assumptions](#assumptions-that-tlc-does-not-check) and [Left out](#left-out).

## How the code works

- Discord counts requests in **buckets**. A bucket allows some number of requests (*tokens*) per time window. Each reply
  says how many tokens are left and when the window ends.
- The bot has one `Ratelimit` object per bucket. A request takes a token first. If there is none, it waits in a queue.
- A reply also names the bucket (its *hash*). Until the first reply, the code uses the route's own name. Different routes
  can share a bucket. Each channel or guild (the *major parameter*) has its own.
- When a table of these objects reaches 256 entries, the code removes the ones that look unused.
- The last request of a window sleeps until the window ends and then wakes the queue.
- There is also a **global** limit for the whole bot. A request that hits it closes a *gate*, sleeps and opens it again.
- A request tries up to 5 times. It tries again after a 429 ("too many requests"), a 5xx and some lost connections.
- With `max_ratelimit_timeout`, a request that would wait longer than that raises `RateLimited`.

## Two kinds of buckets

Discord has two kinds of buckets. Both were measured on the real Discord, see
[#235](https://github.com/zacker150/discord.py/pull/235).

| | Fixed window | Steps |
|---|---|---|
| When is a token free again? | All of them when the window ends. | One after each *step*, for example 1 s. |
| `X-RateLimit-Reset` | The end of the window. All replies of a window name the same one. | The time when all tokens are free. Each request moves it one step later. |
| `X-RateLimit-Remaining` | Goes down until the window ends. | Can go up at any time. |
| `retry_after` in the body of a 429 | The same as `X-RateLimit-Reset-After`. | The time until *one* token is free, but at least 0.3 s. |
| Used for | changing a channel, GET members, creating a thread from a message | messages, reactions, webhooks, commands |

Nothing in a single reply says which kind it is. Below, the *window* of a bucket with steps lasts until all its tokens are free.

Example: six messages arrive at once in a new channel (5 tokens, steps of 1 s). The sixth gets a 429 with `retry_after` 0.917
and `X-RateLimit-Reset-After` 4.917. It can go after 0.917 s.

## What is modeled

`HttpRatelimit.tla` has one bucket, the requests that use it, and the global limit:

- both kinds of buckets. The client doesn't know which one it has
- up to 4 requests at the same time, and cancellation at every `await` that can suspend
- the queue, the `_sleeping` lock, the timers, the retries, `max_ratelimit_timeout`
- which window a reply is about, as far as the client can tell from Discord's rounded times
- a reply whose `X-RateLimit-Reset` is wrong: far too late, or a bit too early
- replies in any order and arbitrarily late. The headers and the body arrive in separate steps
- lost replies, 5xx, connection resets, 429s for limits that the headers don't name, and times that aren't finite numbers
- time, in ticks. A window is 2 ticks and a step is one. A tick passes only when no task can run

`HttpBuckets.tla` has the table of buckets: up to 3 routes that share a hash, 2 channels, up to 5 requests, removal of unused
buckets, and a hash that changes. It counts tokens and 429s too, but its windows have no length, and no reply is late. So the
two kinds are the same there.

`TwoLimiters.tla` has two `Ratelimit` objects that count the same bucket and never learn it. That is so for two processes with
one token, and for two routes whose replies name no hash. It counts the tries of each request. It has both kinds of buckets, but
only the proposed design.

`HttpReopen.tla` puts a client around `HttpRatelimit.tla` that is closed and started again while requests wait. See
[A client that is closed](#a-client-that-is-closed).

`LostReply.tla` has requests whose reply is lost although Discord may have handled them, and the nonces of messages. See
[A lost reply](#a-lost-reply).

The constant `Fixed` holds the names of the bugs to treat as fixed. `{}` is the code as it is. `Careless` holds mistakes
that a fix could make.

`Pointless` in the model compares the client with Discord's real state. The other checks of waiting use what the client
believes, so they can't notice that it believes something wrong.

## Properties

| Property | In plain words | Kind |
|---|---|---|
| `EveryRequestEnds` | Nobody waits forever. In `TwoLimiters.tla` too. | liveness |
| `NoForeseeable429` | No request gets a 429 for its bucket if the client could know that from the replies it has seen. | safety |
| `NoIdleTokens` | Time never passes while a request waits and a token is free, or the window is over. | safety |
| `NoPointlessWait` | Time never passes while a request waits, if Discord has a free token and a reply has said so. | safety |
| `TokensAreReturned` | `outgoing` is exactly the number of requests that hold a token. None leaks, also in a merge. | safety |
| `NoSendDuringGlobal` | Nothing is sent while the client knows that the global limit is on. | safety |
| `CancelIsPrompt` | A cancelled request ends at once. | safety |
| `NoWaitBeyondMaximum` | Nobody waits if the next token comes later than `max_ratelimit_timeout`. | safety |
| `RefusedOnlyWhenEmpty` | `RateLimited` is raised in advance only if no token is left. | safety |
| `GlobalNeverRaises` | A global limit never raises `RateLimited`, as its documentation says. | safety |
| `HarmlessResetsAreRetried` | A GET or DELETE is retried after a connection reset while there are tries left. | safety |
| `NoAddedDuplicates` | No fix repeats a POST where today's code stops. | safety |
| `IdleBucketIsClean` | An unused bucket has an empty queue once its window is over, so it can be removed. | safety |
| `LockIsHeldBySleeper` | The `_sleeping` lock is held only by a request that sleeps on it. | safety |
| `RetryWaitsForItsWindow` | A retry never waits for a window that its reply says nothing about. | safety |
| `OneLimiter` | Requests that share a bucket use the same `Ratelimit` object, as soon as their routes know its hash. | safety |
| `No429OnceShared` | A shared bucket causes a 429 only while a request is on its way whose route doesn't know the hash yet. | safety |
| `FairQueue` | Whoever was refused most often is next, and then whoever was called first, also after two queues became one. | safety |
| `NothingForgotten` | An object that is in use, or that knows about used tokens, stays in the table. | safety |
| `NobodyIsStranded` | If nothing is on its way and no window is open, then nobody waits, or the next one can go. | safety |
| `RetryAfterIsEnough` | A request that is refused for the first time goes again when its `retry_after` is over, unless another one was sent first. | safety |
| `OneAsks` | After a window in which a request was refused or two replies named different ends, only one request gets a token until a reply arrives or a second passes. | safety |
| `NoCallFails` | No call uses up its tries, although two objects count the same bucket. It depends on the sizes, see [below](#why-these-sizes-are-enough). | safety |

`TypeOK` in each module only checks that the variables have sensible values.

The code tolerates 429s that it can't foresee, and so does `NoForeseeable429`. It makes an exception (the variable `excused`) once
Discord has counted a request whose headers never reached the client, or once a request is retried although its first try was
counted. `NoPointlessWait` allows for tokens that the client holds back for requests whose outcome it doesn't know yet (`kept`).
In a bucket with steps it only counts once replies have shown that there are steps (`proof`), and not in a window with a 429.
If both kinds are possible, it makes the exception `excused` too in a fixed window: a 429 for a hidden limit can look like
proof of steps, see [Known limits](#known-limits). Nothing else needs that: `BothKinds.cfg` with `Failures = 0` passes without
the exception too (403,127 distinct states). After a wrong time, `NoForeseeable429` makes an exception until a later reply is
right and the next window begins (`misled`). `No429OnceShared` also allows for a request that was given up before its route
knew the hash.

In `HttpBuckets.tla` no behavior goes on forever, because the requests are finite and each window serves one of them. So
`NobodyIsStranded` is enough to show there that every waiting request ends.

`NoAddedDuplicates`, `TokensAreReturned`, `LockIsHeldBySleeper` and `FairQueue` hold today. The `Careless` configs show that they
can fail.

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

The model contains these changes. [Where model and code differ](#where-model-and-code-differ) has the exceptions. They are all
in `discord/http.py`. Two small functions in `discord/utils.py` read the times, for webhooks too.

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
| `LimitHeaderLost` | Use the headers before reading the body. Use those of a 429 too if they say "0 left". After such a 429 the request goes back into the queue, see [below](#others-who-use-the-bucket). |
| `RetryBeforeReset` | After a 5xx that says "0 left", wait for the longer of the backoff and the end of the window that this reply is about. If that is over the maximum, raise `RateLimited`. |
| `EndlessDelay` | A 429 whose `retry_after` isn't a finite number raises `HTTPException`. A reset header without a usable time is ignored. Finite numbers have no upper limit. |
| `ResetErrno` | Keep today's check. Also retry if the method is GET or DELETE, and the error or its direct cause is a `ConnectionResetError`. A POST is never repeated more often than today. The library here repeats more, see [A lost reply](#a-lost-reply). |
| `DiscoveryLost` | When a route learns its hash, the objects of all its channels move to the new keys. |
| `SharedBucketReplaced` | The object that is already there stays, and `merge_into` ends the other one, see [below](#one-bucket-one-object). |
| `EvictsLive` | Remove a bucket only if its window is over. |

### Which window is a reply about?

`InFlight` and `StaleReset` need the answer. Without it, tokens used in one window also count in the next one, and requests
wait for nothing. `X-RateLimit-Reset` minus `X-RateLimit-Reset-After` is the time on Discord's own clock when it answered.
The client keeps that time and the end of the last known window. It also keeps when it learned about them, on its own clock. A
request that was sent then or later is **news**: Discord answered it later, so it can't be late, whatever its times say. *Then*
counts too, because the clock of Windows moves in steps of 1/64 s before Python 3.13.

`Ratelimit._judge` compares, from the top:

| The reply | Meaning | What `update` does |
|---|---|---|
| has no usable times, or is the first one | unknown | The own count goes on. The later end counts, or that of the news. |
| isn't news, and names an end before the known window was seen | late | Nothing. |
| isn't news, and names no later end than the known one, but our timer has fired | late | Nothing. |
| anything else after our timer has fired | the next window | The own count starts again at `limit - outgoing`. |
| is news, but was made before the known one | one of the two is wrong | Like unknown. |
| was made after the known end, or up to 5 ms before it | the next window | As above. |
| names another bucket hash and another end | another bucket | Like the next window. The last reply decides, as today. |
| anything else | the known window | The own count goes on. The latest end counts if there can be steps, see [below](#buckets-that-count-by-steps). |

- **The end of a window.** A reply that took long makes the window look longer than it is, never shorter. So among the replies
  of one window the fastest one sets the end.
- **A wrong time** in one reply can't mislead the client for good, because news replaces it. Two replies of one window can also
  name different ends. If steps don't explain that, and they differ by more than the request took, one is wrong. Then the client
  takes the earlier end, because to wait for the later one could take years. A single request asks there, see
  [below](#others-who-use-the-bucket).
- **Rounded times.** A window that begins just when the last one ends can seem to begin earlier. If our timer has fired, the
  later end shows that it is a new window, and `update` stores that it began at the end of the last one. If the timer hasn't
  fired, the client allows for 5 ms. Times in whole seconds can be off by more. Then the two ends differ, and the client takes the
  earlier one, as for a wrong time. A 429 is possible then.
- **The token of a late request.** When a window begins, the client keeps one token for each request that isn't finished,
  because Discord may count it in the new window. If the last reply of the request is late, Discord didn't, and the token is
  free again. The replies of this window can already say that fewer are left (`_left`). Then it isn't.
- **A retry** waits for the window that its own reply calls empty. After a late reply it waits only for the backoff.

### Buckets that count by steps

- **Learning the kind.** The client believes in a fixed window until it has proof. Two replies of one window prove steps if their
  ends are at least one step apart, and one length of a step explains both (`_learn_step`). So does a 429 whose `retry_after` is
  at most the length of a step, or 0.3 s if a step is shorter than that (`refuse`). Two replies that name the same end, but not the
  same number of tokens, prove a fixed window.
- **Wrong proof.** If the first reply of a later window shows that a step must be longer than the client thinks, then the
  client forgets the steps and learns again. Without that, 3,000 calls whose `Reset-After` is off by up to 300 ms wait for
  19,007 s together. With it they wait for 11,531 s, and today for 14,187 s.
- **The end.** With steps, all ends are right, and the latest one counts. No reply contradicts another one.
- **The length of a step.** With `used` tokens in use, the last one was free again after `Reset-After`, so a step is at least
  `Reset-After / used` long. The client uses that. It can be a bit short. Then the client counts too many steps until the end, and
  requests wait longer than they have to.
- **Sending.** The timer runs at each step and not only at the end. The number of free tokens is the limit, minus the steps
  until the end, minus the requests on their way. Each reply and each request that ends count them again.
- **After a 429** somebody else uses the bucket too. If every object sent at each step, most of these requests would be refused.
  So only the refused request uses the next step. The rest wait until all tokens are free, see
  [Others who use the bucket](#others-who-use-the-bucket).
- **`max_ratelimit_timeout`** is compared with the time until one token is free. After a 429 only the refused request uses the next
  step, so the others compare the time until all tokens are free, and raise `RateLimited` at once if that is too long. Whenever a
  request takes a token, the next one is free a step later. So the others compare again then. If a step is longer than the
  maximum, all but the first in the queue raise at that moment, and not after a wait that is too long.
- **A 5xx that says "0 left"** names no `retry_after`. Its retry waits until all tokens are free.

Seconds that a call takes on average, on one client that has the bucket for itself, and 429s per run. This is the
simulation of [#235](https://github.com/zacker150/discord.py/pull/235):

| Traffic | Bucket | Current code | Fixed | 429s, current code | 429s, fixed |
|---|---|---|---|---|---|
| 12 requests at once | 5, steps of 1 s | 4.0 | 3.1 | 4.3 | 0.0 |
| 12 requests at once | 5, window of 5 s | 5.1 | 4.3 | 0.0 | 0.0 |
| 30 requests at once | 5, steps of 1 s | 12.3 | 11.7 | 40.2 | 0.0 |
| 30 requests at once | 5, window of 5 s | 14.3 | 13.3 | 0.0 | 0.0 |
| 60 requests spread over 60 s | 5, steps of 1 s | 2.0 | 1.1 | 13.8 | 0.0 |
| 60 requests spread over 60 s | 5, window of 5 s | 3.1 | 2.3 | 4.2 | 0.0 |
| 12 requests at once | 5, steps of 0.4 s | 1.9 | 1.5 | 3.2 | 0.0 |
| 12 requests at once | 1, steps of 0.25 s | 3.4 | 3.2 | 0.0 | 0.0 |
| 12 requests at once | 1, steps of 3 s | 21.3 | 18.3 | 0.0 | 0.0 |
| 12 requests at once | 5, steps of 4 s | 14.8 | 10.1 | 4.3 | 0.0 |
| 12 requests at once | 2, steps of 30 s | 169.4 | 138.1 | 3.5 | 0.0 |

### One bucket, one object

When two `Ratelimit` objects turn out to count the same bucket, `merge_into` ends one of them. The other one takes over its
requests on their way and its queue, and `merged_into` names it. Nothing else is shared between the two.

A request doesn't use a `Ratelimit` object directly but through its `_RatelimitToken`, which follows `merged_into` to the end
each time. So it doesn't matter how often an object is merged, in which order, or what the request does meanwhile. The table
never holds an object that was merged: `_share_ratelimit` changes each key that led to it.

The queue is a heap. The place of a request in it is the number of its 429s, and then the number of its call. So two queues
can become one without a request losing its place.

### Merged while a request sleeps

With steps, a refused request sleeps beside the queue until the next step, and then takes its token without asking. Its object can be
merged meanwhile. `HttpBuckets.tla` has merges but no time, and `HttpRatelimit.tla` has time but one object. `MergedRetry.tla` has
both: replies that take time, windows, steps, the global limit, lost replies, cancellations, and a merge of any two objects at
any reply. At the start, another program may have used up the bucket. The model leaves out wrong times and `max_ratelimit_timeout`, and the client knows from the start whether there are steps.

Nobody waits forever, because whoever is in a queue always has somebody who will wake it (`NobodyIsStranded`):

- The timer of the object that stays isn't touched by a merge. The timer of the other one ends, and its queue is woken as far as
  there are tokens.
- If the object that stays has no timer and no token left, then requests that hold its tokens are on their way, and the last one
  of them opens the next window.
- The sleeper follows `merged_into` when it wakes up, so its token is counted in the object that stays. `_is_retrying` stays with the object
  that it had. So after a merge two requests can sleep for one object. Both take a token, the count goes below zero, and the
  next step or window evens it out.

An edit that holds its turn (`_edit_turn` in `discord/utils.py`) while its request waits needs nothing else from the limiter, so it ends with
its request (`EveryRequestEnds`).

| Property | In plain words | Kind |
|---|---|---|
| `NobodyIsStranded` | Whoever waits in a queue has a timer, or a request that holds a token or is about to take one. | safety |
| `TokensAreReturned` | `outgoing` is the number of requests that hold a token, also after a merge. | safety |
| `FlagHasOwner` | `_is_retrying` is only set while a request sleeps. | safety |
| `EveryRequestEnds` | Nobody waits forever. | liveness |

`test_merge_while_a_refused_request_sleeps` in `tests/test_http_ratelimit.py` does the same with random traffic on the real code.

### Others who use the bucket

Two processes with one token count the same bucket, each on its own. So do two routes of one client if no reply names a hash.
Each `Ratelimit` object then hands out all tokens of the window, and there are 429s that no client can avoid. But a call fails
after five of them. Four rules see to it that a refused request gets its turn first:

1. **A refused request goes back into the queue, in front.** That is a 429 that says "0 left". It gives its token back, and
   whoever was refused more often is next. It doesn't sleep beside the limiter, where new requests would take the tokens of the
   next window. If `retry_after` is later than the reset, the 429 is about another limit. Then the request sleeps for that long
   first, and the others don't wait for it. In a bucket with steps, a request that was refused for the first time goes again after
   its `retry_after`, whatever the client counts. Only one request of an object does that at a time. If it is refused again, then
   others were faster, and it waits until all tokens are free, like the rest.
2. **After a window with a 429, one request asks first.** The limit is what it was, but only one request is sent. Its reply says how
   many tokens the others have left. If it takes more than a second, the rest are sent without it. If all refused
   requests went at once, most would be refused again. In the row "3 processes, 20 to 60 ms" of the table below, 271 calls
   would fail, and with 4 processes 972. With steps it would be 181 and 818. If everybody used each step after a 429, it would be
   271 and 1,035.
3. **The same holds after two replies that named different ends.** The client took the earlier end, which can be too early.
   No call fails without this rule, but there are more 429s: 1,729 instead of 567 in 3,000 calls whose times are all off by up
   to 300 ms. Today there are 1,064.
4. **An object whose requests were not refused begins its next window 10 ms late.** So the refused requests of the others reach
   Discord before its new ones. Each window starts 10 ms later for that, also for a bot that has the bucket for itself. The
   table after the next one shows what it is good for.

A request is still sent at most five times. New requests don't starve: each refused one goes in front four times at most. With
`max_ratelimit_timeout`, a refused request raises `RateLimited` as before if the wait is too long.

`repro/dup.py` measures it: a bucket of 5 per 5 s or with 5 steps of 1 s, 12 calls at once on each object, 150 runs, and the time
that a request needs in each direction.

| Bucket | Who shares it | A request takes | Calls | Failed, current code | Failed, fixed | 429s, current code | 429s, fixed |
|---|---|---|---|---|---|---|---|
| window | 3 routes, no hash | 20 to 60 ms | 5,400 | 190 | 0 | 6,265 | 5,845 |
| window | 3 routes, no hash | 50 to 300 ms | 5,400 | 209 | 0 | 6,205 | 5,690 |
| window | 2 processes | 20 to 60 ms | 3,600 | 0 | 0 | 2,262 | 2,095 |
| window | 2 processes, 30 calls each | 20 to 60 ms | 9,000 | 276 | 2 | 7,175 | 5,981 |
| window | 3 processes | 20 to 60 ms | 5,400 | 190 | 0 | 6,265 | 5,845 |
| window | 3 processes | 50 to 300 ms | 5,400 | 209 | 0 | 6,205 | 5,690 |
| window | 4 processes | 20 to 60 ms | 7,200 | 615 | 0 | 10,626 | 10,521 |
| window | 4 processes | 50 to 300 ms | 7,200 | 636 | 13 | 10,898 | 9,910 |
| steps | 3 routes, no hash | 20 to 60 ms | 5,400 | 2,079 | 1 | 15,562 | 4,922 |
| steps | 3 routes, no hash | 50 to 300 ms | 5,400 | 2,061 | 1 | 15,489 | 4,753 |
| steps | 2 processes | 20 to 60 ms | 3,600 | 790 | 0 | 7,712 | 2,102 |
| steps | 2 processes, 30 calls each | 20 to 60 ms | 9,000 | 3,182 | 0 | 25,556 | 5,346 |
| steps | 3 processes | 20 to 60 ms | 5,400 | 2,079 | 1 | 15,562 | 4,922 |
| steps | 3 processes | 50 to 300 ms | 5,400 | 2,061 | 1 | 15,489 | 4,753 |
| steps | 4 processes | 20 to 60 ms | 7,200 | 3,576 | 37 | 23,745 | 7,095 |
| steps | 4 processes | 50 to 300 ms | 7,200 | 3,582 | 34 | 23,644 | 6,954 |

3 routes without a hash behave exactly like 3 processes, so their rows are the same.

Failed calls with and without the head start of 10 ms (rule 4). The last six rows are a bucket of 1 per second, 12 calls on each
object, 150 runs:

| Traffic | Current code | Fixed, no head start | Fixed |
|---|---|---|---|
| `fuzz.py`, window, no faults | 463 | 110 | 27 |
| `fuzz.py`, window, faults | 398 | 69 | 36 |
| `fuzz.py`, window, faults and maximum | 475 | 130 | 66 |
| `fuzz.py`, steps, no faults | 1,634 | 100 | 25 |
| `fuzz.py`, steps, faults | 1,113 | 63 | 25 |
| `fuzz.py`, steps, faults and maximum | 1,136 | 111 | 53 |
| 1 per second, 2 processes, 20 to 22 ms | 99 | 89 | 0 |
| 1 per second, 2 processes, 20 to 60 ms | 97 | 95 | 23 |
| 1 per second, 2 processes, 50 to 300 ms | 89 | 89 | 67 |
| 1 per second, 3 processes, 20 to 22 ms | 559 | 573 | 278 |
| 1 per second, 3 processes, 50 to 300 ms | 559 | 557 | 544 |
| 1 per second, 4 processes, 50 to 300 ms | 1,433 | 1,442 | 1,436 |

With one token per window and more than two processes, the fix gains little: about 20% of the calls fail in both versions if the
delays vary. The 3 more failures in the last row are chance. In 1,600 other runs of the same traffic 15,368 of 76,800 calls fail
today, and 15,115 with the fix.

`repro/fuzz.py` sends random traffic over 2 to 5 routes that share buckets, with hashes that arrive late, change, flip or are
missing. 300 runs each. The delays of each request come from the seed of the run, so the same seeds always give the same
numbers. The rows without faults use the seeds from 0, those with faults the seeds from 1000, and those with a maximum the seeds
from 2000:

| Bucket | Traffic | Failed, current code | Failed, fixed | 429s, current code | 429s, fixed | Seconds until the calls return, current code | Fixed |
|---|---|---|---|---|---|---|---|
| window | no faults, 27,824 calls | 463 | 27 | 13,458 | 4,583 | 515,735 | 597,663 |
| window | timeouts, connection resets, 502s and slow bodies | 398 | 36 | 11,668 | 4,507 | 327,192 | 373,611 |
| window | the same, `max_ratelimit_timeout`, and no hash ever changes | 475 | 66 | 12,238 | 4,806 | 428,852 | 449,442 |
| steps | no faults, 27,824 calls | 1,634 | 25 | 21,387 | 3,786 | 435,933 | 567,010 |
| steps | timeouts, connection resets, 502s and slow bodies | 1,113 | 25 | 16,274 | 3,250 | 276,630 | 349,527 |
| steps | the same, `max_ratelimit_timeout`, and no hash ever changes | 1,136 | 53 | 17,985 | 3,533 | 373,433 | 432,193 |

In the runs without faults in which some replies name no hash, 194 calls fail today and 22 with the fix (with steps 722 and
22). The calls wait longer in total: those that fail today wait for their turn. In the runs with faults a call also gives up
after some time. That happens about as often as today: 1,884 and 2,026 calls do today in a fixed window, and 1,903 and
1,993 with the fix. With steps it is 1,775 and 1,932 today, and 1,784 and 1,887 with the fix.

Single runs can differ in both directions. In 4 of the 900 runs with a fixed window, and in 2 of the 900 with steps,
one to 3 more calls fail than today.

If Discord gives a bucket a new hash while 4 routes use it (`repro/rename.py`, 200 runs, 14,400 calls), today 381 calls
fail with 9,513 429s. With the fix none fails, and there are 610 429s. With steps, 2,584 fail with 29,626 429s today, and with the
fix none does, with 381 429s.

### A second event loop

All times are on the clock of the event loop, as today. So the code also works on a loop with its own clock, such as the one in
`tests/fakes/clock.py`.

`Client.clear()` allows a client to be used again, also in another `asyncio.run()`. Today its limiters from the first loop stay.
If a window was open then, requests in the second loop wait for a time on the wrong clock, or raise `RuntimeError: Event loop is
closed`. With the fix, `static_login` forgets all limiters and the end of the global limit if it runs in another loop than last
time, because their timers and times belong to that loop. The second loop starts without knowledge, like a new client, so it can
get one 429 for a bucket that is still in use. It never waits for the first loop. A second login in the same loop keeps
everything. **The model does not cover this**, `repro/test_reopen.py` does.

### A client that is closed

An *opening* of the client lasts from a login until `Client.close` has run all cleanup and closes the HTTP session. In this section,
"before" means commit `42bdac57`, which has all fixes above.

Before, closing didn't end the wait of a request: in the queue, for the global limit, or before the next try. Each try took the
session that was there at that moment. So what happened after the wait depended on luck:

| State of the client when the wait ends | Before | Now |
|---|---|---|
| closed | `RuntimeError: Session is closed` after the whole wait | a `RuntimeError` at once, when the client is closed |
| closed and cleared | `AttributeError: '_MissingSentinel' object has no attribute 'request'` after the whole wait | the same `RuntimeError` at once |
| started again in the same event loop | The request is sent, for example a message from before the restart. | the same `RuntimeError` at once, and nothing is sent |

Now a request belongs to the opening in which it was made (`_Opening` in `discord/http.py`). Closing ends all its waits, and it looks
once more before each try. It gives its token back, like a cancelled request. The limiters stay, so the next start
knows what is used up. There is one exception: Discord has counted the requests that were on their way, but their replies are lost.
So the next start can get a 429, as after any lost reply. The error is also a `ClientException`, which `Client.login` documents.

What the cleanup of `Client.close` sends goes on as before, even if it has to wait for a rate limit: `cog_unload`, `teardown`,
`Translator.unload`, and code in an overridden `close`. So does a request that was under way when `close` was called.

#### Calls that wait before their request

`HTTPClient.request` can't know how long ago the library was called. So a call that waits *before* it makes a request has to remember
the opening itself, and looks after the wait. Otherwise the next start would go on with it:

| What waits | For what | When the client is closed |
|---|---|---|
| `Message.add_files`, `Message.remove_attachments`, `Thread.add_tags`, `Thread.remove_tags`, `Thread.edit`, `ForumChannel.create_tag`, `ForumChannel.edit`, `Guild.edit` | the edits of the same list that came before (`_edit_turn`) | The error comes when those end, which is at once. |
| `delete_after`, `Message.delete(delay=...)` | the delay | The background task ends. Nobody waits for it, so there is no error. The message stays. |
| `Messageable.history`, `pins`, `archived_threads`, `fetch_guilds`, `entitlements`, `fetch_members`, `bans`, `audit_logs`, `PollAnswer.voters`, `Reaction.users`, `ScheduledEvent.users`, `SKU.subscriptions` | the bot, until it wants the next page | The next page raises the error. Items that are there already still come. |
| `purge` | a second after each 100 messages | The error comes at once. |
| `async with channel.typing()` | 5 seconds between two requests | The background task ends. The bot's own code in the block goes on. |
| methods that make one request after another, for example `Guild.edit`, `Member.edit`, `User.send` without a channel | nothing between the requests | A reply that arrives just when the client is closed raises the error, so that the method doesn't go on. |

These need nothing of that kind:

- `CommandTree.sync` with a translator: closing the client removes the translator, and then the call raises a `TranslationError`.
- Interactions and webhooks keep the HTTP session that they were given, so a later start never sends their calls. That
  includes their `delete_after` and `add_files`. See [webhook-ratelimit](../webhook-ratelimit/README.md).
- Requests to the gateway, such as the members of a guild, don't use HTTP.
- Waits in the bot's own code, such as a `tasks.loop`. The bot calls the library after the wait, so this is a new call.

#### The model

`HttpReopen.tla` checks this together with all invariants of `HttpRatelimit.tla`:

| Property | In plain words | Kind |
|---|---|---|
| `OwnOpening` | A request is sent only in the opening in which the library was called. | safety |
| `HasSession` | No request is tried while there is no session. | safety |
| `EndsWithClient` | No time passes while somebody waits for a request of an opening that is over. | safety |
| `CleanupWorks` | The library ends no request before the session is closed. | safety |
| `NoForeseeable429`, `NoIdleTokens` | The next start knows the limits, and old requests don't hold it up. | safety |
| `TokensAreReturned` | An old request leaves no token behind. | safety |
| `EveryRequestEnds`, `EveryCallEnds` | Nobody waits forever, also if the client stays closed. | liveness |

The constant `Slips` is `{}` for the library as it is here, `{"LookAgain"}` for the code before, and otherwise a mistake that the fix
could make. With `Turns`, a call waits for any time before it makes its request. `tests/test_closed_requests.py` checks the same on the
real code, and `tests/test_paging.py` has the iterators.

Discord may have carried out a request that raises this error. A reply can arrive just when the client is closed: aiohttp has it, but
the library handles it only after the close. Then a request that worked raises too, so that its caller doesn't go on. One that
was refused handles the reply as always and would go back to the queue. It doesn't wait there any more, so it must not leave an
entry in it: the next start keeps the queue, and each such entry would use up the token of a request that waits
(`LateReply` in the model, `test_refusal_that_arrives_after_the_client_was_closed`).

Each handler of the bot that waits for a request at the close ends with this error. While the client is closed, the library's own
error handlers log it only at debug level: those for events, commands, views, modals, dynamic items, `tasks.loop` and `cog_unload`.
The same goes for the log of asyncio about a task that runs such a handler. The bot's own error handlers get the error as always.
If the client was started again meanwhile, then it is logged as an error.

The model has one event loop. A request that is made while the client is closed isn't in it: it raises before it touches a
limiter. A bot that catches the error and calls again after the restart makes a new request, which is sent.

### A lost reply

A connection can end before the reply arrives. Discord may have handled the request by then, and the client can't know. In this
section, "before" means the library without these repeats.

| Request | Before | Now |
|---|---|---|
| A channel message: `send`, `reply`, `forward` | The bot gets an error, although the message may be there. If the bot sends it again, it is there twice. | It is sent again with the same nonce and files. The call returns the message, and it is there once. There is one exception, see [Known limits](#known-limits). |
| GET, DELETE | repeated after a connection reset, but not if the connection was closed in an orderly way or in the middle of the reply | repeated in all these cases |
| PUT, PATCH | error | repeated |
| A POST that creates something else, for example a thread | error | error |
| Any request, if the errno is 54 or 10054 | repeated | repeated |

54 is a connection reset on macOS. 10054 is one on Windows with a `SelectorEventLoop`, which isn't the default.

There are 5 tries in all, with the pauses that were there before: 1, 3, 5 and 7 seconds. What counts as a lost reply is in
`_is_connection_lost` in `discord/http.py`. A timeout isn't one, nor is a connection that was never made: these raise the error as
before.

**The nonce is a key.** Each message of `Messageable.send` has a nonce, either the bot's own or a random one, and `enforce_nonce`.
For such a message, Discord answers a repeated nonce with the message that is there already. Its documentation says that it
remembers a nonce for "the past few minutes". It was measured to do so after 300 seconds, and no longer after 420. So the library
sends a message again only within 240 seconds after the first try that Discord may have handled (`NONCE_SECONDS`). A try that isn't
done by then is given up, for example the upload of a big file on a slow line. It takes that or a long rate limit to get there. Then
the bot gets the error of that first try.

**The bot gets the error that matters.** If a try after a lost reply would have to wait for longer than `max_ratelimit_timeout`, the
error is the lost connection, and not `RateLimited`. That one would mean that nothing was sent. For a message, a 5xx counts
like a lost reply here, unless it is the first reply and names a long limit itself. Then, and after a 5xx to any other request, the
bot gets `RateLimited`, as before.

**Each try counts.** Discord counts the lost request and the next one. So a request gives its token back after the loss and takes
another one after the pause. It goes before requests that were made later, and doesn't hold them up during the pause. If the lost
request began a new window, then no reply has named its end, and the next try can get one 429.

**How long a call can take.** An edit or another safe request has no end like the 240 seconds. If its bucket is empty after the loss,
the call waits until that window is over, and doesn't fail at once as before. A reply that is broken each time, such as a damaged
gzip body, takes 5 tries and 16 seconds.

**Closing the client ends it.** The pause ends, and nothing is sent any more. If closing the client is what ended the connection,
the bot gets the error of the connection at once.

#### Requests that aren't the same when they are done twice

All PUT, PATCH and DELETE routes of `discord/http.py` were checked. Two are not repeated:

| Request | Why |
|---|---|
| `PATCH /guilds/{id}/scheduled-events/{id}` with the `status` completed or canceled | Discord refuses to end an event a second time (403, code 180000). The same is assumed for cancelling it. Starting one twice works. |
| `PATCH /guilds/{id}` with an `owner_id` | The bot isn't the owner any more after the first time. |

These are repeated, and the second time has an effect that can be seen:

- **A DELETE can raise `NotFound`, because the first try has deleted it already.** The client doesn't take a 404 for a success. It
  could mean something else, such as a channel that is gone. The same happens after a 5xx, and if aiohttp repeats the
  request by itself, which it does once for GET, PUT and DELETE. The client can't see that one.
- New tags of a forum, new prompts of the onboarding and new files of a message get other IDs. They are there once.
- Pins, reactions, a new name of a thread and joining a thread leave no second trace, such as another system message. This was
  measured by sending each of them twice, see [discord-behaviour.md](../discord-behaviour.md#rest).
- A change that is made between the two tries is overwritten, also if it is a later edit by the bot itself. The methods that change
  the files of a message, such as `Message.add_files`, take turns, so these keep their order.

#### The model

`LostReply.tla` checks this together with the bucket, the clock and most invariants of `HttpRatelimit.tla`. There are three kinds of
requests: `Keyed` (a message), `Safe` (GET, PUT, PATCH, DELETE), and all others. Discord handles the request or doesn't before the
connection ends. The body of any reply can be lost too, also that of a 429 or a 5xx. The client has used the headers by then.

| Property | In plain words | Kind |
|---|---|---|
| `ReturnedMadeOne` | A call that returned made exactly one object, or its change is there. | safety |
| `ReturnedMadeOneMessage` | The same for messages only. It also holds after a 5xx. | safety |
| `KeyedNeverTwo` | A message is never there twice, however its call ends. Nor is it if the bot repeats the call with the same nonce. | safety |
| `OthersNeverTwo` | Nothing else is made twice because of a lost reply. | safety |
| `LostReplyIsRepaired` | The bot gets no error for a message or a safe request while there are tries left. | safety |
| `ClosedSendsNothing` | Nothing is sent after the client was closed. | safety |
| `NoForeseeable429`, `TokensAreReturned` | Each try has a token of its own, and gives it back. | safety |
| `QueueIsInLine` | Whoever was refused most often is next, and then whoever was called first. A request that lost its reply keeps its place. | safety |
| `EveryRequestEnds` | Nobody waits forever. | liveness |

The constant `Slips` is `{}` for the library as it is here, `{"GiveUp"}` for the code before, and otherwise a mistake that the fix could
make. `tests/test_lost_replies.py` plays every order of up to 5 faults on the real code, and compares the calls, the number of
objects and the result with these rules. It also has the cases that the model leaves out, such as real connections, and the error that
the bot gets with `max_ratelimit_timeout`.

### What users would notice

- A call returns as soon as its reply is there. Today the call that uses the last token returns only when the window ends.
  The next call waits instead. The number of requests per window stays the same.
- `asyncio.wait_for` and `task.cancel()` take effect at once.
- With `max_ratelimit_timeout`: all tokens of a long window can be used. After that `RateLimited` is raised at once, without
  a request. A global limit is waited for, however long it is.
- In buckets with steps, a waiting request goes as soon as one token is free, not when all are.
- A 5xx that says "0 left" is retried after the reset, which can be later than today. After a 429 that says so, a request
  waits for `retry_after` as today, but it can then have to wait for its turn.
- After a 429, the other requests to the bucket wait until all tokens are free, and then a single one asks first. The rest wait
  for its reply, but for one second at most.
- Fewer calls fail after five 429s if several processes use one token.
- On Linux, a GET or DELETE is retried after a connection reset, up to 5 tries. The library here repeats more, see
  [A lost reply](#a-lost-reply).
- An odd 429 raises `HTTPException` and not a `KeyError`, `TypeError` or `ValueError`.
- `Ratelimit` no longer has `reset_after`, `dirty`, `is_expired`, `_sleeping`, `_refresh` and `_wake_next`, and it is no
  context manager any more: `acquire` has moved to `_RatelimitToken`. `HTTPClient` no longer has `_global_over`. All of these are
  internal.

### Tests of the fix

The tests run the real library code with a fake network and a fake clock. An exception in a callback of the event loop, where
no caller would see it, fails the test.

| File | Tests | Current code | With the fix |
|---|---|---|---|
| `repro/test_repro.py`: the bugs. Each test states the correct behavior. | 44 | 43 fail | all pass |
| `repro/test_shared.py`: routes that share a bucket. | 10 | 9 fail | all pass |
| `repro/test_guards.py`: behavior that works today and that a fix must keep. | 17 | all pass | all pass |
| `repro/test_window.py`: which window is a reply about, and when does it end? | 102 | 67 fail | all pass |
| `repro/test_reopen.py`: a second event loop, and a second login in the same one. | 7 | 5 fail | all pass |
| `repro/test_steps.py`: buckets that count by steps, the same traffic in a fixed window, and 429s that name another bucket. | 50 | 38 fail | all pass |
| `repro/test_strangers.py`: others who use the bucket, objects that are merged more than once, and short runs of `hang.py`, `rename.py`, `dup.py` and `fuzz.py`. | 96 | 68 fail | all pass |

`repro/mutate.py` removes or changes one piece of the fix at a time. Each of these 173 changes makes a test fail.

These tests came first, and the simulations below use the same small stand-in for Discord. `tests/test_http_ratelimit.py` checks the
same behavior with the shared fakes in `tests/fakes`, and it runs in CI.

`repro/stress.py` sends random traffic on the fake clock, with lost requests, global limits, and `X-RateLimit-Reset` in
milliseconds, in whole seconds or missing. 1,500 runs each:

| Bucket | | Current code, with timeouts | Fixed, with timeouts | Current code, no timeouts | Fixed, no timeouts |
|---|---|---|---|---|---|
| window | Runs that got stuck | 88 | 0 | 0 | 0 |
| window | Cancellations that came late | 33 | 0 | - | - |
| window | Buckets that couldn't be removed | 145 | 0 | 0 | 0 |
| window | 429s for a bucket | 1,208 | 37 | 720 | 0 |
| steps | Runs that got stuck | 79 | 0 | 0 | 0 |
| steps | Cancellations that came late | 22 | 0 | - | - |
| steps | Buckets that couldn't be removed | 139 | 0 | 0 | 0 |
| steps | 429s for a bucket | 1,265 | 126 | 1,545 | 135 |

A timeout cancels a request. If that happens in flight, its headers are lost. That explains the last 37 in a fixed window. With
steps, any lost reply can lead to a 429 later, because the request may have moved the end.

`repro/stress.py waiting` compares how long requests wait: one bucket of 5 per 5 s or with 5 steps of 1 s, 60 requests in 60 s,
200 runs. Both versions get the same requests and the same delays. The numbers are seconds, all 12,000 requests together:

| Bucket | Network | Code | Until accepted by Discord | Until the calls return | 429s |
|---|---|---|---|---|---|
| window | fast | current | 21,236 | 29,900 | 561 |
| window | fast | fixed | 21,312 | 21,793 | 0 |
| window | replies overtake each other | current | 28,945, and 5 calls failed after five 429s | 47,937 | 3,015 |
| window | replies overtake each other | fixed | 23,965 | 33,519 | 0 |
| window | one of 5 replies takes 4 or 12 s | current | 44,635 | 74,182 | 1,056 |
| window | one of 5 replies takes 4 or 12 s | fixed | 58,999 | 78,015 | 0 |
| window | one of 4 requests takes 3 s | current | 35,647 | 45,114 | 1,595 |
| window | one of 4 requests takes 3 s | fixed | 38,940 | 39,180 | 0 |
| steps | fast | current | 15,457, and 7 calls failed after five 429s | 22,422 | 2,664 |
| steps | fast | fixed | 11,024 | 11,505 | 0 |
| steps | replies overtake each other | current | 17,683, and 20 calls failed after five 429s | 34,796 | 2,595 |
| steps | replies overtake each other | fixed | 14,013 | 23,567 | 0 |
| steps | one of 5 replies takes 4 or 12 s | current | 32,002 | 59,963 | 1,596 |
| steps | one of 5 replies takes 4 or 12 s | fixed | 30,484 | 49,500 | 0 |
| steps | one of 4 requests takes 3 s | current | 25,717 | 33,278 | 1,658 |
| steps | one of 4 requests takes 3 s | fixed | 23,565 | 23,805 | 0 |

With very slow replies, requests wait longer than today if new ones keep coming. The client keeps a token for each request whose
window it doesn't know. Today it sends instead, and gets the 429s. One bot, a bucket of 5 per second, 0.3 to 1.0 s in each
direction, 100 runs, average seconds per call:

| Traffic | Window, current code | Window, fixed | Steps, current code | Steps, fixed |
|---|---|---|---|---|
| 30 requests at once | 7.4 | 6.8 | 6.5 | 6.1 |
| 60 requests at once | 13.1 | 12.2 | 11.0 | 10.6 |
| 60 requests spread over 20 s | 2.5 | 2.9 | 1.9 | 1.9 |
| 60 requests spread over 12 s | 5.8 | 6.5 | 4.4 | 4.9 |
| 100 requests spread over 30 s | 3.8 | 5.2 | 2.3 | 2.6 |
| 100 requests spread over 20 s | 8.2 | 9.8 | 6.0 | 6.9 |

```
uv pip install -p .venv -e '.[voice,test]'
.venv/Scripts/python -m pytest -q specs/http-ratelimit/repro
```

## Configs

These use `HttpRatelimit.tla`. If nothing else is said, the bucket has a fixed window:

| Config | Setup | Expected result | Distinct states |
|---|---|---|---|
| `HttpRatelimit.cfg` | all bugs fixed, 2 cancellations, 2 odd replies | no error | 15,012,700 (60 min) |
| `WrongReset.cfg` | all fixed, 5 requests, 1 wrong time, 1 odd reply | no error | 6,969,282 (60 min) |
| `FixedGlobal.cfg` | all fixed, 2 global limits | no error | 12,762,944 (64 min) |
| `NoResetHeader.cfg` | all fixed, but the client can never tell two windows apart | no error, but `NoPointlessWait` is left out | 2,223,530 (8 min) |
| `FixedTimeout.cfg` | all fixed, with `max_ratelimit_timeout` | no error | 1,419,900 (5 min) |
| `TimeoutThree.cfg` | all fixed, 3 tokens, 3 ticks per window, 1 cancellation, and a maximum of 1 tick | no error | 419,797 |
| `ThreeTries.cfg` | all fixed, 3 tries, 3 requests, 1 cancellation, 2 odd replies | no error | 7,278,521 (17 min) |
| `FixedLive.cfg` | all fixed, 3 requests, `EveryRequestEnds` | no error | 3,359,895 (100 min) |
| `AsWrittenNoGlobal.cfg` | only `EndlessDelay` fixed, no global limit, `EveryRequestEnds` | no error | 1,187,994 (27 min) |
| `AsWritten.cfg` | nothing fixed | fails: `HarmlessResetsAreRetried` (the first one found) | 135 |
| `AsWrittenHang.cfg` | nothing fixed | fails: `EveryRequestEnds` | 2,120 |
| `AsWrittenMaximum.cfg` | nothing fixed, with `max_ratelimit_timeout` | fails: `NoWaitBeyondMaximum` | 4,301 |
| `GlobalCancel.cfg` | all but this one | fails: `EveryRequestEnds` | 9,889 |
| `GlobalOverlap.cfg` | all but this one | fails: `NoSendDuringGlobal` | 1,807 |
| `GlobalIgnored.cfg` | all but this one | fails: `NoSendDuringGlobal` | 5,370 |
| `GlobalRaises.cfg` | all but this one | fails: `GlobalNeverRaises` | 198 |
| `TimeoutIgnored.cfg` | all but this one | fails: `NoForeseeable429` | 773 |
| `TokensRefused.cfg` | all but this one | fails: `RefusedOnlyWhenEmpty` | 81 |
| `InFlight.cfg` | all but this one | fails: `NoForeseeable429` | 525 |
| `StaleReset.cfg` | all but this one | fails: `NoForeseeable429` | 4,646 |
| `SleeperOwnsReset.cfg` | all but this one | fails: `NoIdleTokens` | 858 |
| `CancelSleeps.cfg` | all but this one | fails: `CancelIsPrompt` | 235 |
| `LimitHeaderLost.cfg` | all but this one | fails: `NoForeseeable429` | 780 |
| `RetryBeforeReset.cfg` | all but this one | fails: `NoForeseeable429` | 12,248 |
| `EndlessDelay.cfg` | all but this one | fails: `EveryRequestEnds` | 220 |
| `ResetErrno.cfg` | all but this one | fails: `HarmlessResetsAreRetried` | 228 |
| `AsWrittenLeak.cfg` | nothing fixed | fails: `IdleBucketIsClean` | 1,093 |
| `CarelessOneLongWindow.cfg` | all fixed, but replies of different windows are not told apart | fails: `NoPointlessWait` | 915 |
| `CarelessRoundedIsLate.cfg` | all fixed, but the first reply of a window that begins just when the last one ends is ignored | fails: `NoForeseeable429` | 1,909 |
| `CarelessWakeJudgesDelay.cfg` | all fixed, but `_wake` looks at the wait and not at the window | fails: `NoWaitBeyondMaximum` | 7,325 |
| `CarelessTrustForGood.cfg` | all fixed, 1 token per window, but a wrong time is believed although later replies contradict it | fails: `NoForeseeable429` | 1,856 |
| `CarelessKeepLateToken.cfg` | all fixed, but the token of a late request is kept until the window ends | fails: `NoPointlessWait` | 2,102 |
| `CarelessEdgeForgotten.cfg` | all fixed, but a late reply passes for one of a window whose rounded times begin too early | fails: `NoPointlessWait` | 29,496 |
| `CarelessRetryAnyWindow.cfg` | all fixed, but a retry waits whenever the bucket is empty | fails: `RetryWaitsForItsWindow` | 8,412 |
| `CarelessRetryAnyReset.cfg` | all fixed, but every reset connection is retried | fails: `NoAddedDuplicates` | 118 |
| `CarelessKeepToken.cfg` | all fixed, but a cancelled request keeps its token | fails: `TokensAreReturned` | 26 |
| `EarlyReset.cfg` | all fixed, 1 reply that names an end that is too early | no error | 149,420 |
| `CarelessEverybodyAsks.cfg` | the same, but all waiting requests are sent when two replies named different ends | fails: `OneAsks` | 8,241 |
| `BothKinds.cfg` | all fixed, 3 requests, 2 cancellations, 2 odd replies, both kinds of buckets | no error | 38,206,431 (99 min) |
| `Steps.cfg` | all fixed, a bucket with steps, no faults | no error | 515,723 |
| `StepsThree.cfg` | the same with 3 tokens and 3 steps | no error | 8,005,582 (51 min) |
| `StepsThreeTries.cfg` | steps, 3 tokens, 3 steps, 3 tries, 3 requests, 1 cancellation | no error | 980,458 |
| `StepsCoarse.cfg` | the same with 3 requests and 2 ticks per step | no error, but `NoPointlessWait` and `RetryAfterIsEnough` are left out | 853,830 |
| `StepsGlobal.cfg` | steps, 3 requests, 1 cancellation, 1 global limit | no error | 1,166,018 |
| `StepsTimeout.cfg` | steps, 3 requests, 1 cancellation, 1 odd reply, and `max_ratelimit_timeout` is one step | no error | 4,347,214 (18 min) |
| `StepsTimeoutThree.cfg` | the same with 3 tokens, 3 steps and 4 requests, and no faults | no error | 8,237,239 (48 min) |
| `StepsTimeoutLong.cfg` | steps of 2 ticks, 3 requests, and `max_ratelimit_timeout` is half a step | no error, but `NoPointlessWait` and `RetryAfterIsEnough` are left out | 812,765 |
| `StepsWrongReset.cfg` | steps, 3 requests, 1 reply that names a wrong end | no error | 764,149 |
| `StepsLive.cfg` | steps, 3 requests, `EveryRequestEnds` | no error | 747,563 (43 min) |
| `StepsLiveFault.cfg` | the same, but the limit is known at first, and 1 odd or lost reply | no error | 204,500 (5 min) |
| `CarelessLastEnd.cfg` | like `Steps.cfg`, but the end in the last reply counts, as today | fails: `NoForeseeable429` | 3,552 |
| `CarelessEarlierEnd.cfg` | like `Steps.cfg`, but the earlier of two ends counts, as if one were wrong | fails: `NoForeseeable429` | 554 |
| `CarelessForgetSent.cfg` | like `Steps.cfg`, but the requests on their way are not subtracted at a step | fails: `NoForeseeable429` | 1,093 |
| `CarelessIgnoreRetryAfter.cfg` | like `Steps.cfg`, but a refused request waits until all tokens are free | fails: `RetryAfterIsEnough` | 892 |
| `CarelessNeverLearn.cfg` | like `Steps.cfg`, but the client never learns that there are steps | fails: `NoPointlessWait` | 1,134 |
| `CarelessReleaseIgnoresSteps.cfg` | like `Steps.cfg`, but a request that ends wakes nobody | fails: `NoPointlessWait` | 487 |
| `CarelessEverybodyCountsSteps.cfg` | like `StepsTimeoutThree.cfg` with 3 requests, but after a 429 everybody expects to go at the next step | fails: `NoWaitBeyondMaximum` | 757 |
| `CarelessTakeTellsNobody.cfg` | like `StepsTimeoutLong.cfg`, but a request that takes a token doesn't tell the others | fails: `NoWaitBeyondMaximum` | 43,188 |
| `CarelessKeepLock.cfg` | nothing fixed, and a cancelled request keeps the lock | fails: `LockIsHeldBySleeper` | 341 |

These use `HttpBuckets.tla`:

| Config | Setup | Expected result | Distinct states |
|---|---|---|---|
| `HttpBuckets.cfg` | all fixed | no error | 1,276,391 (10 min) |
| `OneBucket.cfg` | all fixed, 5 requests, 1 channel | no error | 294,737 |
| `BucketsAsWritten.cfg` | nothing fixed | fails: `NothingForgotten` | 502 |
| `DiscoveryLost.cfg` | all but this one | fails: `OneLimiter` | 1,300 |
| `SharedBucketReplaced.cfg` | all but this one | fails: `No429OnceShared` | 4,219 |
| `EvictsLive.cfg` | all but this one | fails: `NothingForgotten` | 722 |
| `EvictsWaiting.cfg` | all but `GlobalIgnored` | fails: `OneLimiter` | 30,435 |
| `CarelessKeepDuplicate.cfg` | all fixed, but whoever uses a second object finishes there | fails: `No429OnceShared` | 1,983 |
| `CarelessForgetInFlight.cfg` | all fixed, but a merge forgets the requests on their way | fails: `No429OnceShared` | 13,567 |
| `CarelessMoveToTheEnd.cfg` | all fixed, but a merge puts one queue behind the other | fails: `FairQueue` | 3,253 |
| `HashChanges.cfg` | all fixed, 5 requests, 3 routes, a new hash for the bucket | no error | 825,083 (8 min) |
| `HashChangesGiveUp.cfg` | the same with 4 requests, some of which are given up, and with removal of unused buckets | no error | 1,405,076 (11 min) |
| `CarelessFollowOnce.cfg` | like `HashChanges.cfg`, but a request follows only the first merge | fails: `TokensAreReturned` | 314,541 |
| `CarelessFollowOnceWaits.cfg` | the same mistake | fails: `NobodyIsStranded` | 554,777 |

These use `TwoLimiters.tla`:

| Config | Setup | Expected result | Distinct states |
|---|---|---|---|
| `TwoLimiters.cfg` | 4 requests on each object | no error | 25,861 |
| `TwoLimitersUneven.cfg` | 1 request on one object, 3 on the other, 1 token per window | no error | 325 |
| `TwoLimitersLive.cfg` | 2 requests on each object, 1 token per window, `EveryRequestEnds` | no error | 1,451 |
| `CarelessRetryBeside.cfg` | like `TwoLimiters.cfg`, but a refused request sleeps beside the limiter, as today | fails: `NoCallFails` | 39,142 |
| `CarelessAllRetry.cfg` | like `TwoLimiters.cfg`, but all refused requests go at once | fails: `NoCallFails` | 35,235 |
| `TwoLimitersSteps.cfg` | 3 requests on each object, a bucket with steps | no error | 9,574 |
| `TwoLimitersStepsLive.cfg` | 2 requests on each object, a bucket with steps, `EveryRequestEnds` | no error | 4,093 |
| `CarelessEveryStep.cfg` | like `TwoLimitersSteps.cfg`, but after a 429 every object goes on using each step | fails: `NoCallFails` | 10,351 |
| `CarelessNoHeadStart.cfg` | like `TwoLimitersUneven.cfg`, but new requests get no later start | fails: `NoCallFails` | 440 |

These use `HttpReopen.tla`, with 3 requests on a bucket of 2 tokens, and 2 openings if nothing else is said:

| Config | Setup | Expected result | Distinct states |
|---|---|---|---|
| `Reopen.cfg` | 1 cancellation, 1 odd or lost reply, 1 global limit | no error | 26,850,549 (54 min) |
| `ReopenSteps.cfg` | a bucket with steps, 1 cancellation, 1 global limit | no error | 15,748,008 (34 min) |
| `ReopenThree.cfg` | 3 openings, 1 odd or lost reply | no error | 14,750,122 (30 min) |
| `ReopenLive.cfg` | the limit is known at first, and another program may have used it up, no faults, `EveryRequestEnds` | no error | 1,740,603 (46 min) |
| `ReopenLiveFaults.cfg` | the limit is known at first, 2 requests, 1 cancellation, 1 odd or lost reply, 1 global limit | no error | 1,483,780 (40 min) |
| `ReopenStepsLive.cfg` | a bucket with steps that is known or used up at first, 2 requests, 1 odd or lost reply, 1 global limit, `EveryRequestEnds` | no error | 6,523,480 (63 min) |
| `ReopenTurns.cfg` | `Turns`, the limit is known at first, 1 global limit | no error | 354,197 |
| `ReopenTurnsLive.cfg` | `Turns`, 2 requests, 1 odd or lost reply, 1 global limit, `EveryCallEnds` | no error | 938,322 (15 min) |
| `ReopenSentLater.cfg` | the code before | fails: `OwnOpening` | about 1,400 |
| `ReopenNoSession.cfg` | the code before | fails: `HasSession` | about 900 |
| `ReopenWaitsOn.cfg` | the code before | fails: `EndsWithClient` | about 2,500 |
| `CarelessCheckOnly.cfg` | a request looks before each try, but closing ends no wait | fails: `EndsWithClient` | about 2,000 |
| `CarelessEndAtOnce.cfg` | the waits end when `close` is called, before the cleanup | fails: `CleanupWorks` | about 190 |
| `CarelessHoldToken.cfg` | a request whose wait ends keeps its token | fails: `TokensAreReturned` | about 400 |
| `CarelessForgetLimits.cfg` | the next start has new limiters | fails: `NoForeseeable429` | about 2,500 |
| `CarelessLateOpening.cfg` | `Turns`, and a request belongs to the opening in which its call stops waiting | fails: `OwnOpening` | about 280 |
| `CarelessSkipCheck.cfg` | a request whose wait has just ended doesn't look again | fails: `HasSession` | about 900 |
| `CarelessLeaveEntry.cfg` | another program has used up the bucket, and a request that is refused just after the close stays in the queue | fails: `NoIdleTokens` | about 52,000 |

These use `MergedRetry.tla`, with 3 requests, 2 objects, 2 tries, and a bucket of 2 tokens with steps, if nothing else is said. Those that must fail have 3 tries:

| Config | Setup | Expected result | Distinct states |
|---|---|---|---|
| `MergedRetry.cfg` | 1 cancellation, 1 global limit | no error | 5,335,706 (6 min) |
| `MergedRetryFaults.cfg` | 1 lost reply or 5xx, 1 global limit | no error | 17,881,951 (31 min) |
| `MergedRetryTries.cfg` | 3 tries, 1 cancellation | no error | 1,045,375 |
| `MergedRetryThree.cfg` | 3 objects, 1 cancellation | no error | 7,745,632 (23 min) |
| `MergedRetryWindow.cfg` | a fixed window, 1 cancellation, 1 global limit | no error | 3,237,476 |
| `MergedRetryLive.cfg` | 1 cancellation, `EveryRequestEnds` | no error | 918,821 (41 min) |
| `MergedRetryLiveGlobal.cfg` | 1 global limit, `EveryRequestEnds` | no error | 2,627,898 (79 min) |
| `MergedRetryReached.cfg` | shows that a request sleeps while its object is merged, others wait and the global limit is on | fails: `NeverMergedWhileAsleep` | about 10,000 |
| `CarelessWakeNobody.cfg` | a merge wakes nobody | fails: `NobodyIsStranded` | about 420,000 |
| `CarelessSleeperStays.cfg` | the sleeper takes its token from the object that it had | fails: `TokensAreReturned` | about 4,700 |
| `CarelessKeepFlag.cfg` | a sleeper that is cancelled leaves `_is_retrying` set | fails: `FlagHasOwner` | about 180 |

These use `LostReply.tla`, with a message and another request, 3 tries, and 2 faults on a bucket of 2 tokens, if nothing else is said. Discord
remembers a nonce for 3 ticks, and the client sends a message again for 2. Those that must fail have one request, and mostly 2 tries and
1 fault:

| Config | Setup | Expected result | Distinct states |
|---|---|---|---|
| `LostReply.cfg` | a request without a key, lost replies or 5xx, 1 cancellation | no error, but `OthersNeverTwo` is left out, and `ReturnedMadeOne` is checked for the message only | 2,076,254 (2 min) |
| `LostReplyKinds.cfg` | a safe request, 1 cancellation, 1 global limit | no error | 22,340,068 (20 min) |
| `LostReplyOthers.cfg` | a request without a key, 1 cancellation, 1 global limit | no error | 5,069,883 (4 min) |
| `LostReplySteps.cfg` | the same with a bucket with steps | no error | 7,583,568 (7 min) |
| `LostReplyThree.cfg` | one request of each kind, 2 tries, 1 lost reply, 1 cancellation, 1 global limit | no error | 26,765,186 (41 min) |
| `LostReplySameKey.cfg` | the bot makes the call twice with one nonce, while Discord remembers it | no error | 11,543,410 (12 min) |
| `LostReplyLive.cfg` | `EveryRequestEnds` | no error | 3,908,488 (64 min) |
| `LostReplyGivesUp.cfg` | the code before | fails: `LostReplyIsRepaired` | 23 |
| `CarelessRepeatAll.cfg` | every request is repeated | fails: `OthersNeverTwo` | about 140 |
| `CarelessNewKey.cfg` | each try has its own nonce | fails: `KeyedNeverTwo` | about 180 |
| `CarelessNewKeyReturned.cfg` | the same | fails: `ReturnedMadeOne` | about 290 |
| `CarelessNoDeadline.cfg` | a message is sent again, however late | fails: `KeyedNeverTwo` | about 2,200 |
| `CarelessSlowTry.cfg` | 2 requests, and the last try of a message can take as long as it needs | fails: `KeyedNeverTwo` | about 23,000 |
| `CarelessOneToken.cfg` | 2 requests, and the next try uses the token of the lost one | fails: `NoForeseeable429` | about 4,600 |
| `CarelessLostToken.cfg` | the token of the lost try isn't given back | fails: `TokensAreReturned` | 23 |
| `CarelessSendClosed.cfg` | the pause goes on after the client is closed | fails: `ClosedSendsNothing` | about 120 |
| `KnownLimitErrno.cfg` | a request without a key is repeated after errno 54 and 10054 | fails: `OthersNeverTwo` | about 210 |
| `KnownLimit5xx.cfg` | a request without a key is repeated after a 5xx | fails: `OthersNeverTwo` | about 210 |
| `LostReplyReached.cfg` | shows that a call is repaired | fails: `NeverRepaired` | about 200 |
| `LostReplyReachedLate.cfg` | shows that it can be too late for the next try | fails: `NeverTooLate` | about 380 |
| `LostReplyReachedTwice.cfg` | shows that a safe request can be applied twice | fails: `NeverAppliedTwice` | about 200 |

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
- `StepTimer` belongs to the proposed design, and only to buckets with steps. `Steps.cfg` takes it.
- `Wrong` is a reply with a wrong time. `WrongReset.cfg` and `CarelessTrustForGood.cfg` take it.
- `PassGate` in `HttpBuckets.tla` is a wait that the `GlobalIgnored` fix removes. Only configs that must fail take it.

Every other step is taken in both designs.

### Why these sizes are enough

- 2 tokens per window is the smallest number where one can be used while another is free. With 2 steps, one token can be free
  before the rest are. The configs with `Three` in their names have a step in the middle too. A third token matters for
  `max_ratelimit_timeout`: only then can one request take the next step while another one still waits for a later one.
- A step of one tick is enough for everything that depends only on how many steps are left. That is not so for
  `max_ratelimit_timeout`, which is at least one tick: it can be shorter than a step only if a step has more ticks.
  `StepsTimeoutLong.cfg` has that, with steps of 2 ticks and a maximum of 1.
- 4 requests give one that is answered, one that is late, one that waits and one that arrives later. Every bug shows up with
  4 requests or fewer.
- 2 tries give a first and a last one. The code treats all tries before the last one alike, except for the backoff time. With steps,
  a second refusal is treated differently from the first one. `StepsThreeTries.cfg` and `ThreeTries.cfg` have 3 tries for that.
- Faults and steps need no more than 3 requests at once: one whose reply is lost or late, one that is refused, and one that waits.
  `Steps.cfg` has 4 requests, so that 2 replies can overtake each other while others wait.
- 4 requests in `HttpBuckets.tla` can create a bucket, wait with it, push it out and use it again.
- An object that took over another one can only be merged again if there is a third one. So `HashChanges.cfg` has 3 routes, and one
  new hash. 3 requests create the 3 objects, and 2 more can wait or be on their way.
- `TwoLimiters.cfg` has 3 tries, which is harder than the 5 of the code. 4 requests on each object use up 4 windows, more than one
  request has tries. The head start only matters if one object has new requests for each window in which the other one is refused.
  1 request against 3 is the smallest case of that: 1 token per window, 3 tries.
- That `TwoLimiters.cfg` passes doesn't prove that no call can ever fail. With 2 requests against 5 and 3 tries, one can: it loses
  each try in another way. With 4 or 5 tries that size passes (9,033 distinct states), and so do 3 against 6 with 5 tries
  (33,247). With steps, 4 requests on each object need 4 tries or more: with 3 a call fails, with 5 none does (37,862). There can
  be traffic with more requests that uses up 5 tries as well, and `repro/dup.py` has a few such calls.

`HttpRatelimit.tla` also passes with other sizes: 5 requests and 1 cancellation (247,716 distinct states), 3 ticks per window, 3
tries, 1 cancellation and 2 odd replies (3 requests, 5,640,139), 2 cancellations with 2 global limits (3 requests, 353,359), and 3
tokens, 3 ticks per window, a maximum of 2 ticks and 1 odd reply (3 requests, 5,003,318). With steps it passes with 3 tokens
and a maximum of 2 ticks (3 requests, 493,943), with 3 tries (3 requests, 134,890), and with both 3 tries and a maximum of
1 tick (3 tokens, 3 requests, 523,376). Of the invariants, only `NoWaitBeyondMaximum` was checked with steps of 2 ticks and 4
requests (2 tokens, a maximum of 1 tick, 3,242,172), or 3 tokens (3 requests, a maximum of 1 tick, 5,672,390, or of 3 ticks,
5,954,515). `EveryRequestEnds` with steps was only checked with one fault, and then only from a
bucket whose limit is known, or with 2 requests from every start (210,341).

### Where model and code differ

None of these can hide a problem that was found, but they are not checked:

- After a 429 that names an unknown bucket, the code leaves the route where it is. In `HttpBuckets.tla` the route follows it.
  `repro/test_steps.py` has such 429s.
- While a refused request sleeps because `retry_after` is later than the reset (or to let its own `retry_after` pass), the code
  still remembers that its token wasn't used. If it is cancelled then, the token is free at once. That is right, because
  it wasn't sent again.
- In `HttpRatelimit.tla` and `HttpReopen.tla`, a request keeps its token during the pause after a connection reset. The code gives it
  back. `LostReply.tla` does that too.
- In `HttpRatelimit.tla`, requests that were refused equally often are in the order in which they joined the queue. In the code they
  are in the order of their calls. `LostReply.tla`, `HttpBuckets.tla` and `MergedRetry.tla` do that too.
- The code learns steps from the body of a 429 even if its headers were about a window that is over. The length of a step belongs to
  the bucket and not to a window. The model does the same, but there both parts are never from different kinds of buckets.
- In `HttpRatelimit.tla`, a `retry_after` is never shorter than a tick, and the check that it is at most a step isn't needed.

## Assumptions that TLC does not check

- Code between two `await`s takes no time compared with a window.
- `asyncio.Lock`, futures and loop timers work as documented. A timer may fire one tick of the loop's clock early.
- A request that is cancelled reaches Discord before the cancellation or not at all.
- Every request ends at some point. aiohttp has a 5 minute default timeout.
- A message that is sent again and given up after 240 seconds reaches Discord within the next minute or not at all.
- The computer doesn't sleep between a lost reply and the end of the next tries, see [Known limits](#known-limits).
- `Limit`, `Remaining` and `Reset` fit one of the two kinds. In `Steps.cfg` and the like a step is one tick, so the client always
  learns its exact length. `StepsCoarse.cfg` has 2 ticks per step. There the client can take a step for shorter than it is.
- A `retry_after` of at least 0.3 s, although one token is free earlier, isn't in the model. `repro/test_steps.py` has it. So are
  429s that name another bucket.
- Token counts in replies are correct. So are finite times, except for the one wrong `X-RateLimit-Reset` in `WrongReset.cfg` and
  `EarlyReset.cfg`. Wrong values of `X-RateLimit-Reset-After` or of both are covered by `repro/test_window.py` only.
- In `TwoLimiters.tla`, a request takes far less time than a window, and the refused requests of one object reach Discord before the
  new ones of the other. In reality the head start for that is 10 ms, and a request can take longer than that. Then calls can
  still fail, as `CarelessNoHeadStart.cfg` shows and `repro/dup.py` measures. Both objects know from the start whether there are
  steps.
- When several requests are due, the event loop runs them all soon. Requests can overtake each other then: a new request may
  take the token that a waiting one was just woken for. With an endless stream of new requests a waiting one has no
  guarantee. This is the same today.

## Known limits

These are real, but the fix would cost more than it gives.

- **A request made from inside a request can hang, with or without the fixes.** The callbacks of `Client(http_trace=...)` are
  awaited in the middle of a request. If one of them awaits a request to the same bucket, the inner one can need the token that
  the outer one holds. This always happens on the first use of a route, when only one token is known. Measured with a real local
  server for `on_request_start` and `on_request_end` (`repro/reentry.py`): it hangs until the outer request is cancelled, and the
  bucket works again after that. Once the limit is known, it works while tokens are free. **The model does not cover this.** Send
  from such a callback with `asyncio.create_task`, and don't wait for the task. Logging handlers are not affected: they can't
  await.
- **A route can have hidden limits, and only a 429 names their buckets.** Such a 429 says nothing about the usual bucket, so that
  one keeps its hash and its tokens, and only the refused request waits. Other requests can run into the same limit. A 429 that
  names a bucket which the client already knows for this channel or guild counts as a new hash of the route. If the route followed
  each such 429, all its requests would wait for the hidden limit: with 2 per 600 s for one in ten requests, the others would wait
  for 13,185 s together instead of 3,912 s in a fixed window (today 5,335 s), and for 19,832 s instead of 2,378 s with steps (today
  3,891 s). If the hidden limit is short and counts all requests, it would be better to follow it: 102 calls would fail and not 942.
  Today 2,388 do.
- **A 429 for a hidden limit can look like proof of steps.** That takes a fixed window with 0 tokens left, and a `retry_after`
  that is much shorter than the window. The client then waits for steps that don't exist, for up to one window too long, or gets
  one more 429. The first reply of the next window, or two replies that name the same end, put it right.
- **Creating threads from messages has one window for all channels**: 50 per 300 s. The client has one `Ratelimit` object for each
  channel, so after 50 threads the first request in each other channel gets a 429. It isn't known whether the window is per server
  or per bot, so the fix leaves the keys of the buckets as they are.
- **The client learns about steps late.** Until two requests of one burst were answered, or one got a 429, it waits until all tokens
  are free, as in a fixed window. That is no longer than today, and causes no 429s.
- **Several routes that share a bucket can get 429s until they know its hash.** Each starts with its own `Ratelimit` object, and
  Discord names the hash only in the first reply. These requests are retried, and count on the shared object from then on.
- **Routes whose replies never name a hash, and several processes with one token, go on getting 429s.** Nothing tells the client
  that the bucket is shared. Fewer calls fail than today, but not always none, see [Others who use the
  bucket](#others-who-use-the-bucket). If the bucket has one token and 3 or 4 processes use it, about as many fail as today.
- **Some requests wait longer than today if several objects count one bucket.** The calls that fail today don't wait any more, and
  with the fix they do. After a window with a 429 only one request asks first, which takes as long as its reply does.
- **A request that is cancelled in flight can cause a 429 later.** Its headers never arrive. If Discord counted it in a
  window that no other reply has named yet, the client doesn't know that this window has one token less. Today's code does
  the same.
- **A retry after a 5xx isn't counted as another request.** If tokens are left and the first try was counted, one 429 can follow.
- **A request without a key can still create something twice.** The library repeats every request after a 5xx, and after errno 54 and
  10054, although Discord may have handled it. So a thread, a channel or an invite can be there up to 5 times.
  `KnownLimit5xx.cfg` and `KnownLimitErrno.cfg` show this. A channel message has a key, its nonce.
- **A message can be there twice if the computer sleeps before it is sent again.** The clock of the event loop stands still on Linux and
  macOS meanwhile, so the 240 seconds take longer. If the computer sleeps for more than about 5 minutes between the first try
  and the end of the last one, Discord can have forgotten the nonce.
- **A message that somebody deletes before the next try raises `NotFound`.** Discord answers so if the nonce belongs to a deleted
  message.
- **The client holds back a token for each unfinished request when a window begins.** It is free again only when the reply
  arrives and turns out to be late. With slow replies this takes longer than today, see [Tests of the fix](#tests-of-the-fix).
- **Without `X-RateLimit-Reset` a late reply can make the client wait for up to one window longer than needed.** Nothing
  else in the headers says which window it is about.
- **A finite but absurd time is taken at its word if nothing contradicts it.** After `retry_after: 1e12` the request waits that
  long. If the last reply of a window says "0 left, resets in a year", then no other reply comes that could correct it. Today's
  code does the same.
- **If `X-RateLimit-Reset-After` is often too short, there are more 429s than today.** The earliest end counts. With random
  errors of up to 300 ms there were 2,037 instead of 1,064 in 3,000 calls. If only `X-RateLimit-Reset` is wrong, which today's code
  doesn't use, there were 469 instead of 178. None of the calls failed.

## Looked like bugs, but aren't

- **A route that changes back and forth between two buckets.** A comment in the code says that 429s are unavoidable then. With
  the fix there are fewer, but requests can wait longer than today. A refused request never goes before its own `retry_after`
  is over, also if the last reply was about the other bucket. Without that check, 18 of 216,000 calls failed. With it none did,
  and today 21 do. If only the hash changes and the window stays the same, then the fix keeps counting. There are no 429s if
  one route uses the bucket. If several do, their objects are merged again and again, and there are fewer 429s than today, but
  not none.
- **A 429 with tokens left doesn't stop other requests.** It is about a hidden limit of that request. This stays.
- **A 429 without a `Via` header is not retried.** On purpose: it means a Cloudflare ban.
- **POST is retried after a 5xx, and after errno 54 and 10054.** That is a decision of the library. It doesn't post a message
  twice, because of the nonce. Anything else can be created twice, see [Known limits](#known-limits).
- **Sleeping after the last failed try.** It wastes up to 9 seconds after a 5xx. The fix adds no longer sleep there.
- **`_wake` wakes one request even for a count of 0.** That one finds no token and waits again. The fix does without it.

## Left out

- The files and forms that a request sends, `get_from_cdn`, and the login.
- `X-Ratelimit-Limit` or `X-Ratelimit-Remaining` that aren't whole numbers. They raise `ValueError`, as today.
- A limit of 0. The bucket could never send anything.
- A body that is labeled JSON but isn't. It raises `JSONDecodeError`, as today.
- A global 429 whose body never arrives. The global limit is then not known.
- The limiter for webhooks. The buckets there count by steps too.
- More than two objects that count one bucket. `repro/dup.py` has up to four.
- The repeats that aiohttp makes by itself: GET, PUT and DELETE, once after a lost connection. The client can't see them, so they aren't
  counted.
