# tasks-loop: state of the work (paused)

Scope: `Loop` in `discord/ext/tasks/__init__.py`. Library code is unchanged.

## Files
- `TasksLoop.tla`: the model. `Fixed` = bugs treated as fixed, `Break` = deliberate mistakes that show a property can fail.
- `TasksLoop.cfg` (all fixed), `AsWritten.cfg` (nothing fixed), one config per bug, `Check*.cfg` (property can fail),
  `Deeper.cfg` / `DeeperLive.cfg` (5 calls, 3 faults).
- `repro/vclock.py`: virtual clock. `repro/test_tasks_loop_bugs.py`: one or more strict xfail tests per bug, on the real
  code. `repro/test_tasks_loop_by_design.py`: things that looked like bugs. `repro/proposed-fix.patch`: all smallest fixes.

## Confirmed by a run
- Repro on the current code: 19 xfailed (all 13 bugs), 5 passed. `--runxfail` showed the intended assertion for 18 of
  them; the 19th (`test_start_between_the_end_of_the_task_and_the_restart`) was only run as a strict xfail.
- On a scratch copy of the library with `proposed-fix.patch`: 19 + 5 + the 10 tests of `tests/test_ext_tasks.py` pass.
  The full test suite was not run with the patch.
- Baseline suite, unpatched: 415 passed, 1 failed under load
  (`test_voice_reconnect.py::test_a_handshake_that_hangs_after_a_move_is_retried`); it passes alone.
- Coverage of `TasksLoop.cfg`: every action is taken.

| Config | Result | Distinct states | TLC time |
|---|---|---|---|
| TasksLoop (4 calls, 2 faults, count None/1/2) | no error, safety and liveness | 96,552 | 38 s |
| Deeper (5 calls, 3 faults, count up to 3), safety only | no error | 473,631 | 13 s |
| AsWritten | ErrorsReported violated | 121 | 2 s |
| StaleStop | StopOnlyWhenAsked violated | 5,176 | 3 s |
| StaleCount | CountExact violated | 94,013 | not noted |
| StaleCancelled | CancelEnds violated | 116,802 | 16 s |
| StopExtraRun | StopIsFinal violated | 4,035 | 3 s |
| RetryWaits | RetryAfterBackoff violated | 8,781 | 3 s |
| ChangeIgnored | ChangeTakesEffect violated | 643 | 3 s |
| ChangeBurst | NoInventedBacklog violated | 16,141 | 3 s |
| BeforeOutsideTry | AfterLoopRuns violated | 110 | 4 s |
| AfterErrorHidden | ErrorsReported violated | 1,062 | 6 s |
| CancelInError | AfterLoopSeesCancel violated | 2,415 | 3 s |
| RestartLost | RestartHappens violated | 46,075 | 6 s |
| DoubleRestart | NewestRestartWins violated | 1,183 | 2 s |
| RestartOutlivesCancel | NoRunAfterCancel violated | 1,075 | 4 s |
| CheckOneTask | OneTask violated | 1,326 | 4 s |
| CheckNoBodyAfterCancel | NoBodyAfterCancel violated | 564 | 3 s |
| CheckKeepsRunning | KeepsRunning violated | 64,080 | 5 s |
| CheckCancelledFlag | CancelledFlagIsTrue violated | 6,966 | 3 s |

State counts of failing runs vary a little between runs (4 workers).

## Not confirmed
- `CheckStopEnds`, `CheckCountEnds`, `DeeperLive`: queued for a TLC slot when the work was paused; no result seen. Logs go to
  `/tmp/tl/<config>.log` (Git Bash). An earlier `Deeper` run that included liveness was cut off by a timeout, without an error so far.

## Bugs (lines are in `discord/ext/tasks/__init__.py` at 6a4a72e4)
| Name | Problem | Line | Severity | Smallest fix |
|---|---|---|---|---|
| StaleCancelled | after_loop raises during a cancel: `_is_being_cancelled` stays set, so the next run ignores cancel() and restart() | 281-284, 386 | high | clear it in start() |
| StaleCount | after_loop raises or is cancelled: `_current_loop` keeps its value, so the next run passes `count` and never ends | 281-285, 386 | high | set it to 0 in start() |
| StaleStop | start, stop, cancel in one go, or after_loop raising: the next run ends without running the body | 281-286, 386 | medium | clear the flag in start() |
| ChangeBurst | a shorter interval counts from the last iteration: 24 h to 60 s after 12 h gives 720 iterations at once | 791 | high | use the later of that time and now |
| ChangeIgnored | change_interval() before the first iteration of a `time=` loop does not move the sleep | 790 | medium | recompute then too (relative: now) |
| RetryWaits | `time=` loop: the retry after a handled error waits for the next scheduled time, and the body then runs twice | 222 | high | no scheduled sleep if the last iteration failed |
| StopExtraRun | stop() while sleeping: the body runs once more, up to a day later | 222-251 | medium | check the flag right before the body, except for a retry |
| BeforeOutsideTry | before_loop fails: no error handler, failed() is False. Cancelled there: after_loop is skipped | 210-216 | medium | move it into the `try` |
| AfterErrorHidden | after_loop fails: no error handler, failed() is False | 281 | low | catch, set the flag, call the handler, re-raise |
| CancelInError | cancelled in the error handler: after_loop sees is_being_cancelled() False | 278 | low | set the flag on CancelledError there |
| RestartLost | restart() while after_loop of a cancelled run works is ignored: the loop stays dead | 449-474 | high | register the restart, only skip the cancel |
| DoubleRestart | two restarts: the first one's arguments win, the second raises RuntimeError in an asyncio callback | 465-468 | low | one pending restart, newest wins, start() clears it |
| RestartOutlivesCancel | cancel() or stop() after restart() does not prevent the new run | 417-468 | high | both drop the pending restart |

## Looked like bugs, but aren't (tests in `repro/test_tasks_loop_by_design.py`)
- Catching up after a slow body: commit f1ac2580 describes it. One interval of sleep after the last iteration: ef9bb79e.
- restart() on a finished loop does nothing. cancel() interrupts after_loop of a loop that ended by itself.
- A body that cancels itself and never awaits again: asyncio throws in after_loop instead.

## Seen, outside the model
- `is_being_cancelled()` stays True on a dead loop after after_loop raised; clearing it only in start() leaves that.
- change_interval() in the same event-loop pass as a wake-up makes one sleep too long (10 s to 60 s: 120 s once).
- `Loop.__get__` does not copy `_valid_exception`, so clear_exception_types() on the class does not reach instances.
- After the StopExtraRun fix a stopped loop still sleeps to the end before it finishes; stop() could also wake it.

## Next steps
1. Collect or run `CheckStopEnds` (expect StopEnds violated), `CheckCountEnds` (expect CountEnds violated),
   `DeeperLive` (expect no error). Command, from this folder:
   `python <scratchpad>/tla/tlc.py -noGenerateSpecTE -config X.cfg TasksLoop.tla`
2. Write `README.md` from this file: what is modeled, properties in plain words, bug and config tables, exact commands,
   assumptions (user code ends and does not swallow CancelledError, timers fire, one thread), why the bounds are
   enough (counterexamples use at most 4 calls and 2 faults; Deeper adds one of each), what is left out.
3. Delete this file, commit, send the final reply asked for in the brief.
