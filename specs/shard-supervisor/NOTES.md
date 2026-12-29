# Shard supervisor: state of the work (paused)

Remove this file and `wip/` when `README.md` is written.

## Done

- `ShardSupervisor.tla`: the model, with a `Fixed` constant for 13 bugs.
- Configs: `ShardSupervisor` (all fixed, 2 shards, 1 user call), `TwoUsers`, `TwoUsersSafety`, `AsWritten`, `Coverage`,
  and one per bug. `OneUserComeBack` is a timing experiment: delete it.
- `repro/`: 17 tests against the real client and a local fake Discord. Each states the correct behavior and is a strict
  xfail that only accepts an AssertionError. Setup problems raise SetupError, so they can't pass for a bug.
- `wip/prototype.patch`: a trial of all fixes in `discord/shard.py`. Not applied to the library.
- `wip/make_cfgs.py` writes the configs (run it from the repository root). The `.sh` files are helpers and use `/tmp/shardsup`.

## Bugs, all reproduced against the real library

Lines are in `discord/shard.py`.

| Bug | What happens | Where | Property | Smallest fix |
|---|---|---|---|---|
| ReconnectErrorKillsBot | A socket closed before HELLO during `reconnect()` stops the whole bot with ReconnectWebSocket. | 216-228 | NoSelfInflictedStop | Catch it as `reidentify()` does. |
| ConcurrentConnects | The user and the supervisor, or two user calls, connect one shard at once: two sockets, then "Concurrent call to receive()" stops the bot. | 188-228, 271-288 | OneSocketPerShard | A lock per shard, and look again once it is held. |
| StaleEvent | An event from before the user's reconnect replaces a healthy socket, or undoes `disconnect()`. | 531-536 | DisconnectSticks | The event remembers its socket. Skip it if the shard has another. |
| LaunchIgnoresClose | `close()` during launch: `connect()` retries forever. | 482-489 | CloseEndsConnect | Loop `while not self.is_closed()`. |
| SwallowedCancel | Cancelling `connect()` (Ctrl+C too) during a reconnect attempt is ignored. | 209, 223 | CancelEndsConnect | Remove `except CancelledError: return`. |
| CancelledCloseStopsHalfway | A timeout on `close()` cancels the closing task: `connect()` never ends. | 549, 563 | CloseEndsConnect | `asyncio.shield`. `Client.close` and `__aexit__` have the same pattern. |
| CancelledCallLosesShard | A timeout on `ShardInfo.reconnect()` leaves the shard down for good. | 209, 223, 271-288 | ShardsComeBack | Queue a reconnect event when cancelled, then raise. |
| BackoffInSupervisor | A failed attempt sleeps, up to 1024 s, inside the supervisor. Other shards and the end of `connect()` wait. | 204, 222 | NobodyWaitsForAnothersBackoff | Back off in the shard's own task. |
| QueueStarvation | Strict priorities, and a heap that isn't first come first served from 4 equal events on: a shard that keeps failing starves others. | 517 | ShardsComeBack | A plain `asyncio.Queue`. |
| LaunchRecursion | About 950 failed launch attempts in a row end `connect()` with RecursionError. | 489 | NoSelfInflictedStop | A loop instead of recursion. |
| CloseStopsOnError | If `Translator.unload()` raises, no shard is closed and `connect()` never ends. | 551-552 | CloseEndsConnect | `try/finally`. |
| SocketOpenedDuringClose | A socket that opens in the few loop rounds after `close()` listed the shards is never closed. Its heartbeat thread stays. | 202, 220, 492, 554 | NothingLeftOpen | After connecting, close the socket if the client is closed. |
| ErrorAfterClose | A user connect cut off by `close()` makes `connect()` raise RuntimeError or AssertionError. | 524-539 | NoSelfInflictedStop | Return if closed after `queue.get()`. |

## Confirmed by a run

- Library tests: 416 passed before any work.
- `repro/`, final version: 17 xfailed on the library, 17 passed on the prototype. All ran on Python 3.14 only.
- Current model, no error: `ShardSupervisor` 98,473 states (8 min 32 s on a busy PC), `TwoUsers` 29,410 (3 min 44 s),
  `TwoUsersSafety` 1,375,746 (1 min 17 s), `Coverage` 58,905 (9 s).
- `AsWritten` and 12 per-bug configs failed with the intended property. That was BEFORE two model changes: `close()` got
  the extra step "http", and "identify" is dropped where the queue has no priorities.
- `ErrorAfterClose` failed as intended after the first of those changes, before the second.
- Every action was taken, in the version before both changes. SupLocks and UserLocks belong to the proposed design and
  can't happen in `Coverage`.
- `AutoShardedClient` can't be started again after `close()` and `clear()`: login raises "Session is closed". So a
  clean_close event left in the queue does no harm today.

## Not confirmed

- The per-bug configs and `AsWritten` on the current model.
- Action coverage on the current model, also for SupLocks, UserLocks and CloseEnds.
- That each property can fail. No config here targets OneWorkerPerShard, LaunchFinishes, FatalErrorsEndConnect,
  CloseFinishes or UserCallsEnd.
- That a fatal close code (4014) is starved like "identify" is. The model says so; no test does it.
- The library's own tests on the prototype.
- From reading only: `change_presence()` iterates over the shards while a launch adds to them; a failed `from_client()`
  leaves its socket open (belongs to the gateway model).
- `UserCallsEnd` with `Users = {}` is a tautology, which TLC reports as an error. Leave it out of such a config.

## Next steps

1. Rerun `AsWritten`, the 13 per-bug configs and `Coverage` with `-coverage 1`.
2. Make the liveness check faster. Most of its time goes to the temporal check, not to finding states. `-lncheck final` helps.
3. Check that each property can fail, with a temporary mutation where no bug does it.
4. Compare bounds: three user calls, safety only.
5. Write `README.md`: properties, bugs, configs, assumptions, what is left out, and what looked like a bug but isn't
   (`disconnect()` on a shard that is already down does nothing, as documented; restarting a closed client).
