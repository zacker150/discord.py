# discord.ext.tasks.Loop

`@tasks.loop(...)` turns a coroutine (the *body*) into a background job that runs again and again. A `Loop` object owns at
most one asyncio task and steers it with a handful of flags. This folder holds a TLA+ model of that object and the 16 bugs
that it has in `discord/ext/tasks/__init__.py` at c9cd76e6, called the original library here.
A pull request of its own fixes each bug, except where one covers two. The library has the fix of each bug that has a section
in `tests/test_ext_tasks_loop.py`.

One more bug, `CommandSwallows`, is not in that file but in the commands that a loop can run.

| File | Content |
|---|---|
| `TasksLoop.tla` | The model. `Fixed` lists the bugs treated as fixed, so one model covers the original and the fixed library. |
| `*.cfg` | One setup per check, see "Configs". |
| `../../tests/test_ext_tasks_loop.py` | Tests for each fixed bug, and for behavior that looked like a bug but has to stay. |
| `../../tests/fakes/clock.py` | An event loop whose clock jumps to the next timer, for these tests. Only the clock is fake. |
| `../../tests/test_ext_tasks_end_to_end.py` | Loops in cogs of a real `Bot` that is connected to the fake Discord of `tests/fakes`. |
| `combinations.py` | 4608 combinations of two method calls, half of them with eager tasks. Too slow for every run of the test suite, so pytest does not collect it. |

## What is modeled

- One run of the task: `before_loop`, the first check, the scheduled sleep, the clock-drift sleep, the body, the backoff after a
  handled error, the sleep between iterations, the error handler and `after_loop`.
- `start`, `stop`, `cancel`, `restart` and `change_interval`, called at any moment: by other code while the task waits, or by
  the body, `before_loop`, `after_loop` or the error handler while they run.
- Errors raised by each of those four, and a cancel arriving at every `await`.
- The gap between the end of a task and the moment asyncio calls its done callbacks. `restart()` relies on such a callback.
- The gap between the end of a sleep and the moment the loop wakes up. A late timer counts as part of it.
- A body that is slower than the interval, so that the loop has to catch up.
- With `Eager = TRUE`, `asyncio.eager_task_factory` (Python 3.12 and newer), an option of asyncio that a bot can turn on. A new task
  then runs at once, inside of `start()`, until it waits for the first time. So `before_loop` runs before `start()` has returned.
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
| ChangeTakesEffect | A sleep always ends at the next iteration of the newest interval, or at one that was due before the change. |
| NoInventedBacklog | `change_interval()` never makes the loop catch up if it was not behind. |
| BacklogKept | `change_interval()` does not end a catch-up that the new interval still needs. |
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

Lines are those of the original library. Each bug has a config of the same name.

| Name | What goes wrong | Trigger | Where | Severity | Smallest fix | Property |
|---|---|---|---|---|---|---|
| StaleCancelled | The next run ignores `cancel()` and `restart()` | `after_loop` raises while the loop is being cancelled, so the flag is never cleared | 281-284 | high | reset the flags in an inner `finally` | CancelEnds |
| StaleCount | The next run skips past `count` and never ends (or ends early) | `after_loop` raises or is cancelled, so the iteration number is kept | 281-285 | high | same | CountExact |
| RetryWaits | The retry happens at the next scheduled time, and then the body runs twice in a row | a handled error (such as `OSError`) in a `time=` loop | 222 | high | skip the scheduled sleep after a failure | RetryAfterBackoff |
| DoubleRestart | The older arguments win, and a `RuntimeError` appears in an asyncio callback | two `restart()` calls in a row, or `start()` just before the restart happens | 465-468 | low | keep one pending restart, the newest | NewestRestartWins |
| RestartOutlivesCancel | The loop runs on | `cancel()` or `stop()` after `restart()`, for example a cog that is unloaded | 417-468 | high | both drop the pending restart | NoRunAfterCancel |
| RestartLost | `restart()` does nothing and the loop stays dead | `restart()` while `after_loop` cleans up after a cancel | 470 | high | register the restart, only skip the second cancel | RestartHappens |
| StaleStop | The next run ends without running the body | `start()`, `stop()`, `cancel()` in a row, or `after_loop` raises after `stop()` | 281-286, 386 | medium | `start()` clears the flag | StopOnlyWhenAsked |
| StopExtraRun | The body runs once more, up to a day later | `stop()` while the loop sleeps | 222-251 | medium | check the flag right before the body, except for a retry | StopIsFinal |
| ChangeSkipsIteration | An iteration that is due does not run. A `time=` loop also logs a false "Clock drift detected" | `change_interval()` when the time has come but the loop has not woken up yet, for example from another loop with the same `time` | 791-794 | medium | leave an iteration that is due alone | ChangeTakesEffect |
| ChangeIgnored | The loop keeps waiting for the old time | `change_interval()` before the first iteration of a `time=` loop | 790 | medium | recompute then too | ChangeTakesEffect |
| ChangeBurst | Many iterations at once: 720 for a change from 24 h to 60 s after 12 h | `change_interval()` to an interval that is already over | 791 | medium | next iteration = the later of "last + interval" and now | NoInventedBacklog |
| BeforeErrorHidden | No error handler call, no log, `failed()` is False | `before_loop` raises | 210 | medium | report it like an error in the body | ErrorsReported |
| AfterErrorHidden | No error handler call, no log, `failed()` is False | `after_loop` raises | 281 | medium | report it like an error in the body | ErrorsReported |
| CancelInError | `after_loop` is told that nothing was cancelled. If it calls `restart()`, the cancel is lost | `cancel()` while the error handler waits | 278 | medium | set the flag there too | AfterLoopSeesCancel |
| CommandSwallows | `cancel()` and `restart()` are lost: the body goes on, the command runs again in the next iteration, and `is_running()` stays true. A cog that is unloaded leaves such a loop behind | the body awaits `bot.process_commands(message)` or `bot.invoke(ctx)`, and the callback of the command waits when the loop is cancelled | `ext/commands/core.py:368` at 96ee1972 | high, but few loops run commands | the command raises the `CancelledError` after its clean-up, see [command-concurrency](../command-concurrency/README.md) | NoBodyAfterCancel, CancelEnds, RestartHappens |
| YieldOutsideTry | `after_loop` is skipped, though it runs for a `time=` loop | `before_loop` cancels its own `seconds=` loop, or a cancel arrives right after it | 216 | low | move that `sleep(0)` into the `try` (it was there in 1.x) | AfterLoopRuns |
| EagerStart | `stop()` and `cancel()` do nothing and the body runs. `start()` launches a second task, which nothing can end any more, instead of raising. `restart()` is lost. | `asyncio.eager_task_factory`, and `before_loop` calls one of these before its first `await` | 414 | medium, and only with eager tasks | remember the task in its first step, before `before_loop` | StopIsFinal, CancelEnds, OneTask |

ChangeBurst is partly a matter of taste: catching up on missed iterations is intended after a slow body (commit f1ac2580). It
counts as a bug here because the new interval never had those iterations, and the loop was not behind.

## What users notice

- After an error in `after_loop`, the next run starts fresh: `cancel()`, `restart()`, `stop()` and `count` work.
- A failed iteration of a `time=` loop is retried within seconds instead of at the next scheduled time.
- The newest of several `restart()` and `start()` calls wins.
- `cancel()` and `stop()` also drop a restart that has not happened yet.
- `restart()` works while the loop is being cancelled. One exception, as before: hooks of a run that is being
  cancelled cannot restart it. An `after_loop` that keeps its loop alive with `restart()` would otherwise make `cancel()`
  useless. `CheckSelfRestart.cfg` shows this.
- `stop()` never affects a later run.
- `stop()` during a sleep: the loop ends when that sleep ends, without another iteration.
- `change_interval()` never cancels an iteration that is due. The one after it uses the new interval.
- `change_interval()` works before the first iteration of a `time=` loop. Switching to `seconds=` at that point runs the
  body at once, as a new `seconds=` loop does.
- `change_interval()` with an interval that is already over runs the body once, not many times. The catch-up after a slow
  body stays as it was, also if the body sets the interval each time. With a shorter interval, the time that is still to
  catch up on is filled with the new interval.
- Errors in `before_loop` reach the error handler, which logs them by default. A handler that calls `restart()` can spin
  if `before_loop` keeps failing, because nothing waits between the attempts. A body that keeps failing does the same.
- Errors in `after_loop` reach the error handler too. It is called twice in one run if both the body and `after_loop` fail.
- `is_being_cancelled()` is True in `after_loop`, also if the error handler was interrupted.
- `after_loop` always runs once `before_loop` has finished.
- With eager tasks, the methods work in `before_loop` as they do without.

## Known limits

- A stopped loop finishes its current sleep first. Until then `is_running()` is True and `start()` raises.
- A body that calls `cancel()` and does not await anything afterwards is cancelled in `after_loop` instead, at its first await,
  with `is_being_cancelled()` False. If that `after_loop` calls `restart()`, the restart wins.
- `after_loop` cannot undo a cancel, but a separate task that it creates can: it counts as other code. On Python 3.11 and older,
  `asyncio.wait_for` creates such a task for a coroutine.
- An error in the error handler itself is not reported to it again.
- Outside this model: `Loop.__get__` does not copy the exception types, so `clear_exception_types()` on the class does not
  reach the loops of its instances.

## Looked like bugs, but aren't

- After a slow body the missed iterations are caught up. Commit f1ac2580 describes exactly this.
- After the last iteration the loop sleeps one more interval before `after_loop`. Commit ef9bb79e did this on purpose.
- `after_loop` is skipped if `before_loop` raised or was cancelled: the setup did not finish.
- `restart()` on a finished loop does nothing. The docs only promise to restart the internal task.
- `cancel()` interrupts `after_loop` of a loop that ended by itself. The task is still running, and `cancel()` cancels it.

## Configs

TLC with 4 workers and a 2500 MB heap. State counts of failing runs vary a little, because TLC stops at the first error. Times
are from a busy machine.

| Config | Setup | Expected result | Distinct states | Time |
|---|---|---|---|---|
| TasksLoop | every bug fixed; 4 calls, 2 faults | no error | 105,326 | 64s |
| AsWritten | none of the fixes | ErrorsReported violated | 121 | 4s |
| StaleCancelled | every other bug fixed | CancelEnds violated | 129,404 | 20s |
| StaleCount | every other bug fixed | CountExact violated | 101,258 | 9s |
| RetryWaits | every other bug fixed | RetryAfterBackoff violated | 10,186 | 5s |
| DoubleRestart | every other bug fixed | NewestRestartWins violated | 1,205 | 2s |
| RestartOutlivesCancel | every other bug fixed | NoRunAfterCancel violated | 1,073 | 2s |
| RestartLost | every other bug fixed | RestartHappens violated | 123,475 | 26s |
| StaleStop | every other bug fixed | StopOnlyWhenAsked violated | 5,048 | 3s |
| StopExtraRun | every other bug fixed | StopIsFinal violated | 2,437 | 2s |
| ChangeSkipsIteration | every other bug fixed | ChangeTakesEffect violated | 1,840 | 4s |
| ChangeIgnored | every other bug fixed | ChangeTakesEffect violated | 529 | 2s |
| ChangeBurst | every other bug fixed | NoInventedBacklog violated | 2,386 | 6s |
| BeforeErrorHidden | every other bug fixed | ErrorsReported violated | 141 | 2s |
| AfterErrorHidden | every other bug fixed | ErrorsReported violated | 1,661 | 5s |
| CancelInError | every other bug fixed | AfterLoopSeesCancel violated | 13,408 | 7s |
| CommandSwallows | every other bug fixed | NoBodyAfterCancel violated | 26,459 | 12s |
| CommandSwallowsEnd | the same | CancelEnds violated | 330,992 | 36s |
| CommandSwallowsRestart | the same | RestartHappens violated | 330,992 | 58s |
| YieldOutsideTry | every other bug fixed | AfterLoopRuns violated | 1,065 | 2s |
| CheckOneTask | mistake: a restart ignores the check in `start()`; also without the fix `DoubleRestart` | OneTask violated | 1,451 | 4s |
| CheckNoBodyAfterCancel | mistake: no `sleep(0)` after `before_loop` | NoBodyAfterCancel violated | 554 | 2s |
| CheckBacklogKept | mistake: `change_interval()` always starts from now | BacklogKept violated | 9,113 | 6s |
| CheckKeepsRunning | mistake: `change_interval()` loses the timer | KeepsRunning violated | 7,226 | 6s |
| CheckStopEnds | same mistake | StopEnds violated | 5,745 | 6s |
| CheckCountEnds | same mistake | CountEnds violated | 5,434 | 7s |
| CheckCancelledFlag | without the StaleCancelled fix | CancelledFlagIsTrue violated | 6,703 | 3s |
| CheckIdleFlags | without the StaleCancelled fix | IdleFlagsClear violated | 3,662 | 2s |
| CheckSelfRestart | mistake: hooks can undo a cancel | NoRunAfterCancel violated | 7,337 | 3s |
| EagerStart | eager tasks; every other bug fixed | StopIsFinal violated | 4,349 | 18s |
| EagerStartTwice | the same | OneTask violated | 42 | 12s |
| EagerCancel | the same | CancelEnds violated | 247,411 | 163s |
| Eager | eager tasks; every bug fixed; 4 calls, 2 faults | no error | 102,110 | 720s |
| EagerDeeper | eager tasks; every bug fixed; 5 calls, 3 faults, safety | no error | 502,543 | 34s |
| Deeper | every bug fixed; 5 calls, 3 faults, safety | no error | 515,508 | 23s |
| DeeperLive | every bug fixed; 5 calls, 3 faults, liveness | no error | 318,618 | 251s |

A `Check` config shows that a property is able to fail. Its "mistake" is a deliberate one that is not in the code.

`MaxCalls` and `MaxFaults` bound how often methods are called and user code fails. Every bug shows up with at most 4 calls and
2 faults. `Deeper` and `DeeperLive` allow one more of each. One object and one task are enough, because loops share no state.
In `TasksLoop.cfg` with `-coverage 1` every action is taken. In `Eager.cfg` all but `Begin`, which an eager task doesn't need.

## Commands

From this folder, with `tla2tools.jar`:

    java -cp tla2tools.jar tlc2.TLC -config TasksLoop.cfg TasksLoop.tla

From the root of the repository:

    python -m pytest tests/test_ext_tasks_loop.py
    python -m pytest tests/test_ext_tasks_end_to_end.py
    python -m pytest specs/tasks-loop/combinations.py

In the last one, without and with eager tasks, each hook calls each method before or after an await, in both kinds of loop, while other code calls a second
method up to 5 steps later. It takes about ten seconds. Its 16 parts are independent, `-k` selects some of them.

## What TLC does not check

- Real durations, time zones, daylight saving and the choice of the next `time=` value.
- How many iterations a loop catches up on.
- User code that swallows `CancelledError`, and calls from other threads. That commands of the library don't do that is checked
  in [command-concurrency](../command-concurrency/README.md) (`CallerHears`), and with a loop in
  `tests/test_ext_commands_cancelled.py`.
- `add_exception_type`, `remove_exception_type`, `clear_exception_types` and `reconnect=False`. The last one behaves like an
  unhandled error in the body.
- That the Python code matches the model. The tests cover that for each bug and for the combinations above.
