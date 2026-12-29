# Notes: state of the work (paused)

Work in progress. To be replaced by `README.md`.

## Done

- `HttpRatelimit.tla`: one `Ratelimit` object, the request loop and the global rate limit, with 11 bugs in `Fixed`.
- `HttpBuckets.tla`: the table of buckets (hash discovery, sharing, eviction), with 3 more bugs and a second effect of
  `GlobalIgnored`.
- All configs listed below.
- `repro/`: the real `discord/http.py` against a fake session and a fake clock. `test_repro.py` states what should
  happen, so it fails on the current code: 17 failed, 2 passed. The 2 that pass are the macOS and Windows cases of
  `test_ResetNotRetriedOnLinux`.
- Every fix was tried together in a throwaway copy of the library. All 16 tests of modeled bugs pass there. The patch
  isn't committed: `<scratchpad>/http-ratelimit-prototype.patch`.

## Bugs (all reproduced on the real code)

Lines are in `discord/http.py`.

| Name | What happens | Lines | Property |
|---|---|---|---|
| GlobalCancel | A request that sleeps for a global 429 is cancelled. The gate stays closed, so every later request waits forever. | 755-763 | EveryRequestEnds |
| GlobalOverlap | Two requests are told different ends of a global limit. The earlier one opens the gate for all. | 755-763 | NoSendDuringGlobal |
| GlobalIgnored | The gate is checked only before the bucket. Requests that wait for a token, and retries, are sent during a known global limit. | 642-644 | NoSendDuringGlobal |
| GlobalRaises | With `max_ratelimit_timeout`, a long global 429 raises `RateLimited` (the docs say it isn't) and doesn't close the gate. | 732-740 | GlobalNeverRaises |
| TimeoutIgnored | Waiters get a `RateLimited` exception that `acquire` never raises, and `_refresh` resets a window that hasn't ended. They are sent and get a 429. | 442-450, 471-479 | NoForeseeable429 |
| TokensRefused | With `max_ratelimit_timeout`, `acquire` raises although tokens are left. | 464-468 | RefusedOnlyWhenEmpty |
| InFlight | `update` ignores requests still in flight, so too many are sent. | 404-408, 495 | NoForeseeable429 |
| StaleReset | A late reply from the last window shortens the current one. | 419 | NoForeseeable429 |
| SleeperOwnsReset | The end of a window depends on whichever request sleeps in `_refresh`, for the full `reset_after`, not the rest of it. If it is cancelled, or fails late, others wait for a second window. | 442-450, 473-479, 498-500 | NoIdleTokens |
| CancelSleeps | A cancelled request sleeps in `__aexit__` until the window ends. `wait_for(..., 3)` took 603 s. | 493-500 | CancelIsPrompt |
| DeadWaiter | A cancelled waiter stays in the queue, so an idle bucket is never evicted. | 480-484, 457 | IdleBucketIsClean |
| DiscoveryLost | Another channel finds the hash first. This channel's limiter is lost and a new one starts. | 604-612, 693-697 | OneLimiter |
| SharedBucketReplaced | A route finds that it shares a bucket and replaces the limiter in use. | 697 | NothingForgotten |
| EvictsLive | A bucket is evicted after 300 idle seconds even if its window is still open. | 455-457 | NothingForgotten |

Outside the model: "connection reset" is retried for errno 54 and 10054, not for Linux's 104 (line 786). Reproduced.

## Smallest fixes, as modeled

- GlobalCancel: `loop.call_later` opens the gate, not the request. GlobalOverlap: keep the latest end; open only then.
- GlobalIgnored: `while not is_set(): await wait()` at the top of the retry loop, not before the bucket.
- GlobalRaises: skip the maximum check when the 429 is global.
- TimeoutIgnored: let `acquire` raise the future's exception, don't reset, and raise only for those who get no token.
- TokensRefused: move the check into `while self.remaining <= 0`.
- InFlight: `remaining = min(header, remaining + new_limit - old_limit)`; in `__aexit__`, `tokens = self.remaining`.
- StaleReset: never move `expires` backwards.
- SleeperOwnsReset: one `loop.call_at(expires)` timer resets and wakes; the `_sleeping` lock and `_refresh` go away.
  `acquire` must also wake others when it finds the window over (TLC found this in a first draft).
- CancelSleeps: don't sleep in `__aexit__` for a `CancelledError`. DeadWaiter: remove the future from the queue.
- DiscoveryLost: if the hash key is missing, use the object under the route key. SharedBucketReplaced: `setdefault`.
- EvictsLive: `is_inactive` also needs a window that is over.

## Confirmed by a finished TLC run, with the files as committed

Counts are distinct states. For failing configs they vary between runs.

| Config | Result | States |
|---|---|---|
| HttpRatelimit | passes | 185,106 (72 s) |
| FixedGlobal | passes | 268,393 (32 s) |
| FixedTimeout | passes | 100,231 (15 s) |
| AsWrittenNoGlobal | passes: without global limits nobody waits forever | 196,596 (188 s) |
| HttpBuckets | passes | 418,743 (87 s) |
| BucketsAsWritten | fails: NothingForgotten | 141 |
| AsWritten | fails: CancelIsPrompt | 388 |
| AsWrittenHang | fails: EveryRequestEnds | 3,558 |
| GlobalCancel | fails: EveryRequestEnds | 2,996 |
| GlobalOverlap, GlobalIgnored, GlobalRaises, TimeoutIgnored, TokensRefused, InFlight, StaleReset, SleeperOwnsReset, CancelSleeps, DeadWaiter | each fails with the property above | under 3,000 each |
| EvictsWaiting | fails: OneLimiter | 8,237 |
| EvictsLive, SharedBucketReplaced | fail: NothingForgotten | 401, 170 |

`AsWritten` was also run with one property at a time (`MaxTimeout = 1`): all 8 "bad event" properties fail.

## NOT confirmed

- `DiscoveryLost`: in an older version of `HttpBuckets.tla` it wrongly passed, because `Leftover` excused it. `Leftover`
  now looks at which route made the winning object. It must now fail with OneLimiter, but got no TLC slot yet. Until
  then the model doesn't show this bug; the test on the real code does.
- `BucketsLive`: passed with that older version (659,619 states, 223 s), not run with the current one.
- `FixedLive` with its current start state. A larger version (also a cold start) passed: 268,182 states, 175 s.
- Larger bounds (Limit 3; Window 3 with 3 tries; 2 cancellations with global limits), action coverage, and a broken
  copy of the model that should violate LockIsHeldBySleeper. They got no TLC slot in time. The other broken copy
  (a cancelled request keeps its token) violates TokensAreReturned, as it should.
- The full test suite in one quiet run. Run in four parallel parts, 5 voice tests failed under load (4 in
  `test_voice_reconnect.py`, 1 in the DAVE files). Both groups passed when run again (23 and 99 tests).

## Next steps

1. Run the unconfirmed configs. Fix the model if `DiscoveryLost` passes.
2. Read the coverage output: every action must be taken, in the current code or in the fixed design.
3. Write `README.md`: properties, bugs, configs with counts, commands, assumptions, "Looked like bugs, but aren't".
   Candidates for the last one: a successful request sleeps in `__aexit__` (intended pre-emptive wait); 429 headers
   aren't used; hash changes back and forth; retries take no new token; `_wake(0)` wakes one; a first burst on a
   shared bucket uses two limiters.
4. Delete this file.
