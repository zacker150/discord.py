# discord.ext.tasks.Loop

`@tasks.loop(...)` turns a coroutine (the *body*) into a background job that runs again and again. A `Loop` object owns at
most one asyncio task and steers it with a handful of flags. This folder holds a TLA+ model of that object, the bugs it has
in `discord/ext/tasks/__init__.py` at 6a4a72e4, tests that show each bug on the real code, and a tested fix.
The library itself is unchanged on this branch.

| File | Content |
|---|---|
| `TasksLoop.tla` | The model. `Fixed` lists the bugs treated as fixed, so one model covers today's code and the fixed code. |
| `*.cfg` | One setup per check, see "Configs". |
| `repro/test_tasks_loop_bugs.py` | Tests of the correct behavior. They fail on today's code, so they are marked `xfail(strict=True)`. |
| `repro/test_tasks_loop_by_design.py` | Things that looked like bugs, and behavior the fix must keep. They pass with and without the fix. |
| `repro/vclock.py` | An event loop whose clock jumps to the next timer. Only the clock is fake. |
| `repro/proposed-fix.patch` | The smallest fix of every bug, in one patch. |

## What is modeled

- One run of the task: `before_loop`, the first check, the scheduled sleep, the clock-drift sleep, the body, the backoff after a
  handled error, the sleep between iterations, the error handler and `after_loop`.
- `start`, `stop`, `cancel`, `restart` and `change_interval`, called at any moment: by other code while the task waits, or by
  the body, `before_loop`, `after_loop` or the error handler while they run.
- Errors raised by each of those four, and a cancel arriving at every `await`.
- The gap between the end of a task and the moment asyncio calls its done callbacks. `restart()` relies on such a callback.
- Loops with `seconds=` and with `time=`, switching between them, and `count` of None, 1 and 2 (3 in `Deeper.cfg`).

Everything runs on one event-loop thread. Code between two awaits is therefore one step. Time is only an order: a sleep ends
"later".

## Properties

| Property | In plain words |
|---|---|
| OneTask | There is never more than one unfinished task. |
| StopOnlyWhenAsked | A run ends as "stopped" only if `stop()` was called during that run. |
| CountExact | With `count=n`, the body succeeds at most n times per run, and exactly n times if the count ended the run. |
| CancelledFlagIsTrue | While a task exists, `is_being_cancelled()` is true only if this run was cancelled. |
| IdleFlagsClear | Without a task, `is_being_cancelled()` is False and `current_loop` is 0. |
| StopIsFinal | After `stop()` no new iteration starts. The documented retry of a failed one is allowed. |
| NoBodyAfterCancel | After `cancel()` the body does not start again in that run. |
| RetryAfterBackoff | A retry waits for the backoff, not also for the schedule. |
| ChangeTakesEffect | A sleeping loop always sleeps for the newest interval. |
| NoInventedBacklog | `change_interval()` never makes the loop catch up on iterations that were never scheduled. |
| ErrorsReported | An error that ends the run reaches the error handler and `failed()`. |
| AfterLoopRuns | If `before_loop` finished, `after_loop` is called. |
| AfterLoopSeesCancel | If the run was cancelled before `after_loop`, `is_being_cancelled()` is True in it. |
| NewestRestartWins | A restart uses the arguments of the newest `restart()` and raises nothing inside asyncio. |
| NoRunAfterCancel | A restart does not start a run if `cancel()` or `stop()` was called after it. |
| CancelEnds, StopEnds | After `cancel()` or `stop()` the loop ends, unless it is started or restarted again. |
| RestartHappens | An accepted `restart()` leads to a new run, unless a later `cancel()` or `stop()` withdraws it. |
| CountEnds | A loop with a count ends. |
| KeepsRunning | A running loop reaches its body again and again. |

The last five say that something does happen (liveness). They assume that the task keeps getting CPU time, that timers fire,
that asyncio calls done callbacks, and that whatever user code awaits ends at some point. Nobody has to call a method.
Errors are limited to `MaxFaults`, so a body that fails forever is not covered: `stop()` waits for it forever, as documented.

## Bugs

All are reproduced on the real code. Lines are in `discord/ext/tasks/__init__.py`. Each has a config of the same name.

| Name | What goes wrong | Trigger | Where | Severity | Smallest fix | Property |
|---|---|---|---|---|---|---|
| StaleCancelled | The next run ignores `cancel()` and `restart()` | `after_loop` raises while the loop is being cancelled, so the flag is never cleared | 281-284 | high | reset the flags in an inner `finally` | CancelEnds |
| StaleCount | The next run skips past `count` and never ends (or ends early) | `after_loop` raises or is cancelled, so the iteration number is kept | 281-285 | high | same | CountExact |
| StaleStop | The next run ends without running the body | `start()`, `stop()`, `cancel()` in a row, or `after_loop` raises after `stop()` | 281-286, 386 | medium | `start()` clears the flag | StopOnlyWhenAsked |
| StopExtraRun | The body runs once more, up to a day later | `stop()` while the loop sleeps | 222-251 | medium | check the flag right before the body, except for a retry | StopIsFinal |
| RetryWaits | The retry happens at the next scheduled time, and then the body runs twice in a row | a handled error (such as `OSError`) in a `time=` loop | 222 | high | skip the scheduled sleep after a failure | RetryAfterBackoff |
| ChangeIgnored | The loop keeps waiting for the old time | `change_interval()` before the first iteration of a `time=` loop | 790 | medium | recompute then too | ChangeTakesEffect |
| ChangeBurst | Many iterations at once: 720 for a change from 24 h to 60 s after 12 h | `change_interval(seconds=...)` long after the last iteration | 791 | high | next iteration = the later of "last + interval" and now | NoInventedBacklog |
| BeforeErrorHidden | No error handler call, no log, `failed()` is False | `before_loop` raises | 210 | medium | report it like an error in the body | ErrorsReported |
| YieldOutsideTry | `after_loop` is skipped, though it runs for a `time=` loop | `before_loop` cancels its own `seconds=` loop, or a cancel arrives right after it | 216 | low | move that `sleep(0)` into the `try` (it was there in 1.x) | AfterLoopRuns |
| AfterErrorHidden | No error handler call, no log, `failed()` is False | `after_loop` raises | 281 | medium | report it like an error in the body | ErrorsReported |
| CancelInError | `after_loop` is told that nothing was cancelled. If it calls `restart()`, the cancel is lost | `cancel()` while the error handler waits | 278 | medium | set the flag there too | AfterLoopSeesCancel |
| RestartLost | `restart()` does nothing and the loop stays dead | `restart()` while `after_loop` cleans up after a cancel | 473 | high | register the restart, only skip the second cancel | RestartHappens |
| DoubleRestart | The older arguments win, and a `RuntimeError` appears in an asyncio callback | two `restart()` calls in a row, or `start()` just before the restart happens | 465-468 | low | keep one pending restart, the newest | NewestRestartWins |
| RestartOutlivesCancel | The loop runs on | `cancel()` or `stop()` after `restart()`, for example a cog that is unloaded | 417-468 | high | both drop the pending restart | NoRunAfterCancel |

## What users would notice after the fix

- `stop()` during a sleep: the loop ends when that sleep ends, without another iteration.
- A failed iteration of a `time=` loop is retried within seconds instead of at the next scheduled time.
- Errors in `before_loop` and `after_loop` reach the error handler, which logs them by default. A custom handler can now be
  called for them, and twice in one run if both the body and `after_loop` fail.
- `change_interval()` works before the first iteration of a `time=` loop. Switching to `seconds=` at that point runs the body at
  once, as a new `seconds=` loop does.
- `change_interval()` with an interval that is already over runs the body once, not many times. It also drops iterations that a
  slow body still had to catch up on.
- The newest of `start`, `stop`, `cancel` and `restart` wins. One exception, as today: hooks of a run that is being cancelled
  cannot restart it. An `after_loop` that keeps its loop alive with `restart()` would otherwise make `cancel()` useless.
  `CheckSelfRestart.cfg` shows this.

## Known limits, also after the fix

- A stopped loop finishes its current sleep first. Until then `is_running()` is True and `start()` raises.
- A body that calls `cancel()` and does not await anything afterwards is cancelled in `after_loop` instead, at its first await,
  with `is_being_cancelled()` False. If that `after_loop` calls `restart()`, the restart wins.
- `after_loop` cannot undo a cancel, but a separate task that it creates can: it counts as other code.
- `change_interval()` in the same event-loop pass as a wake-up makes one sleep too long (10 s to 60 s gave one sleep of 110 s).
- Outside this model: `Loop.__get__` does not copy the exception types, so `clear_exception_types()` on the class does not
  reach the loops of its instances.

## Looked like bugs, but aren't

- After a slow body the missed iterations are caught up. Commit f1ac2580 describes exactly this.
- After the last iteration the loop sleeps one more interval before `after_loop`. Commit ef9bb79e did this on purpose.
- `after_loop` is skipped if `before_loop` raised or was cancelled: the setup did not finish.
- `restart()` on a finished loop does nothing. The docs only promise to restart the internal task.
- `cancel()` interrupts `after_loop` of a loop that ended by itself. The task is still running, and `cancel()` cancels it.

## Configs

TLC 2 workers, 2500 MB heap. State counts of failing runs vary a little, because TLC stops at the first error.

| Config | Setup | Expected result | Distinct states | Time |
|---|---|---|---|---|
| TasksLoop | every bug fixed; 4 calls, 2 faults | no error | 83,987 | 23s |
| AsWritten | today's code | ErrorsReported violated | 83 | 1s |
| StaleStop | every other bug fixed | StopOnlyWhenAsked violated | 3,701 | 2s |
| StaleCount | every other bug fixed | CountExact violated | 85,611 | 3s |
| StaleCancelled | every other bug fixed | CancelEnds violated | 104,803 | 8s |
| StopExtraRun | every other bug fixed | StopIsFinal violated | 2,644 | 2s |
| RetryWaits | every other bug fixed | RetryAfterBackoff violated | 8,783 | 2s |
| ChangeIgnored | every other bug fixed | ChangeTakesEffect violated | 381 | 1s |
| ChangeBurst | every other bug fixed | NoInventedBacklog violated | 11,519 | 2s |
| BeforeErrorHidden | every other bug fixed | ErrorsReported violated | 66 | 1s |
| YieldOutsideTry | every other bug fixed | AfterLoopRuns violated | 800 | 2s |
| AfterErrorHidden | every other bug fixed | ErrorsReported violated | 1,292 | 1s |
| CancelInError | every other bug fixed | AfterLoopSeesCancel violated | 11,028 | 2s |
| RestartLost | every other bug fixed | RestartHappens violated | 69,113 | 5s |
| DoubleRestart | every other bug fixed | NewestRestartWins violated | 1,001 | 1s |
| RestartOutlivesCancel | every other bug fixed | NoRunAfterCancel violated | 952 | 1s |
| CheckOneTask | mistake: a restart ignores the check in `start()` | OneTask violated | 1,000 | 1s |
| CheckNoBodyAfterCancel | mistake: no `sleep(0)` after `before_loop` | NoBodyAfterCancel violated | 282 | 1s |
| CheckKeepsRunning | mistake: `change_interval()` loses the timer | KeepsRunning violated | 78,369 | 4s |
| CheckStopEnds | same mistake | StopEnds violated | 76,089 | 4s |
| CheckCountEnds | same mistake | CountEnds violated | 74,536 | 5s |
| CheckCancelledFlag | without the StaleCancelled fix | CancelledFlagIsTrue violated | 6,828 | 2s |
| CheckIdleFlags | without the StaleCancelled fix | IdleFlagsClear violated | 3,741 | 1s |
| CheckSelfRestart | mistake: hooks can undo a cancel | NoRunAfterCancel violated | 7,784 | 2s |
| Deeper | every bug fixed; 5 calls, 3 faults, safety | no error | 398,921 | 7s |
| DeeperLive | every bug fixed; 5 calls, 3 faults, liveness | no error | 250,560 | 1min 01s |

A `Check` config shows that a property is able to fail. Its "mistake" is a deliberate one that is not in the code.

`MaxCalls` and `MaxFaults` bound how often methods are called and user code fails. Every bug shows up with at most 4 calls and
2 faults. `Deeper` and `DeeperLive` allow one more of each. One object and one task are enough, because loops share no state.
In `TasksLoop.cfg` with `-coverage 1` every action is taken.

## Commands

From this folder, with `tla2tools.jar`:

    java -cp tla2tools.jar tlc2.TLC -config TasksLoop.cfg TasksLoop.tla

From the repository root:

    python -m pytest specs/tasks-loop/repro              # today's code: 21 xfailed, 9 passed
    python -m pytest specs/tasks-loop/repro --runxfail   # shows the failures

After `git apply specs/tasks-loop/repro/proposed-fix.patch` the second command passes all 30 tests. With the patch, the
416 tests in `tests/` pass, `ruff format --check` is clean, and pyright 1.1.394 reports the same as without it (0 errors,
15 warnings).
`test_every_method_from_every_hook` tries 2304 combinations: each hook calls each method before or after an await, in both kinds
of loop, while other code calls a second method up to 5 steps later.

## What TLC does not check

- Real durations, time zones, daylight saving and the choice of the next `time=` value.
- User code that swallows `CancelledError`, and calls from other threads.
- `add_exception_type`, `remove_exception_type`, `clear_exception_types` and `reconnect=False`. The last one behaves like an
  unhandled error in the body.
- That the Python code matches the model. The tests cover that for each bug and for the combinations above.
