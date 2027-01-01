# Waiting for events

Discord sends a bot *events*: somebody wrote a message, clicked a button, left the server. The library gives each event to

- the handler that the app defined for it, such as `on_message`,
- the extra listeners of a `commands.Bot` (`add_listener`, or a method of a cog),
- every task that waits for it with `await client.wait_for('message', check=...)`. The `check` is a function of the app. The
  first event for which it returns true is the result.

`Client.dispatch` does this. It never awaits, but each `check` runs inside of it, and the app can do anything there: raise an
error, cancel a task, wait for another event, dispatch an event. The connection to Discord calls `dispatch` too, so an error
that gets out of it ends the connection, and with it the bot.

`EventWaiters.tla` is a model of this in TLA+. TLC, its checker, tries every order of events. It found ten bugs in commit
`426b4a3f`, and one more in the class for the connection, which has a `wait_for` of its own.

## What is modeled

| Part of the model | Code |
| --- | --- |
| `Register`, `Start`, `Wake`, `Interrupt` (`Cancel` and `TimeOut`) | `Client.wait_for`, and the task that awaits it |
| `Forget`, `Collected` | How a wait that is over leaves `Client._listeners` |
| `Dispatch`, `Visit`, `Answer`, `AfterLoop` | The first half of `Client.dispatch`. While a check runs (`phase = "check"`), the app can take any other step, also another `Dispatch`. `stack` has the calls that have not returned yet. |
| `NextListener`, `BodyEnds`, `RemoveListener` | `BotBase.dispatch` with `asyncio.eager_task_factory`, which runs a new task at once, up to its first `await` |
| `Close`, `Reopen` | `Client.close`, and `Client.clear` with the next login, in the same event loop or in another one |
| `LoopCloses`, `LeftLoopCloses` | The end of an event loop, before or after the client goes on in another one |
| The same with `Socket = TRUE` | `DiscordWebSocket.wait_for` and the end of `received_message` in `gateway.py` |

A check ends in one of these ways: yes, no, an error, `CancelledError`, or an answer without a truth value, such as the
comparison of two numpy arrays.

The constant `Fixed` lists the bugs treated as fixed. Empty means commit `426b4a3f`. All eleven mean the library with all fixes.

## Bugs

Commit `426b4a3f` has these bugs, and line numbers are those of that commit. Each has a section with its name in
`tests/test_event_waiters.py`, whose tests fail without its fix.

| Name | What happens | Where (in `discord/`) | Trigger | Property violated | Config |
| --- | --- | --- | --- | --- | --- |
| `OwnCancel` | `dispatch` raises `InvalidStateError`. The waiters after this one, the event handler and the listeners miss the event. If it came from Discord, `Client.start` ends with this error, and the bot is offline. | `client.py:570`, `579` | A check cancels its own task, and then returns true or raises | `EveryWaiterAsked`, `EveryEventHandled` | `OwnCancel`, `OwnCancelHandlers` |
| `BadAnswer` | The same, with the error of `bool()`. Before Python 3.13 also if a check raises `StopIteration`, as `next(...)` does, because a future refuses that. | `client.py:573`, `570` | A check returns something without a truth value, such as a NumPy array | `EveryWaiterAsked` | `BadAnswer` |
| `CancelledAnswer` | The same, with `CancelledError`, which is no `Exception`. `Client.start` ends as if it was cancelled. | `client.py:569` | A check asks a cancelled task for its `result()` | `EveryWaiterAsked` | `CancelledAnswer` |
| `NestedEvent` | Waiters are removed by their index in the list. The inner event has changed the list, so another waiter is removed and waits forever, or misses the outer event, or `IndexError` gets out of `dispatch`. | `client.py:583`, `586` | A check dispatches the event that it is checking, and waits end in both | `StaysListed`, `EveryEventHandled` | `NestedEvent`, `NestedEventHandlers` |
| `JoinsEvent` | The new wait returns the event from before it. | `client.py:562` | A check calls `wait_for`, for example to make a task of it | `OnlyNewEvents` | `JoinsEvent` |
| `EndedKept` | The client keeps a wait that is over, with its check and everything that the check refers to, until the same event comes again. | `client.py:2178` | A wait times out or is cancelled, and the event is rare | `EndedNotKept` | `EndedKept` |
| `NeverStarted` | The same, but the check is also still called, until it says yes to an event that nobody gets. | `client.py:2178` | The task of a wait is cancelled before its first step, or the app never awaits what `wait_for` returned | `EndedNotKept` | `NeverStarted` |
| `ClosedLoop` | `dispatch` raises `RuntimeError: Event loop is closed`, and at each later event that the check accepts `InvalidStateError`. The waiters after this one and the handler miss all of these events. | `client.py:579` | An event loop is closed while a task in it waits (`asyncio.run` cancels such tasks first), and the client runs in another loop, since before or after that | `EveryWaiterAsked` | `ClosedLoop` |
| `ClosedKept` | The client keeps a wait whose event loop is closed, and calls its check for each event. | `client.py:2178` | The same, and the check says no | `ClosedNotKept` | `ClosedKept` |
| `ListenerSkipped` | The listener after this one misses the event. | `ext/commands/bot.py:376` | `asyncio.eager_task_factory`, and a listener that removes itself before its first `await` | `EveryListenerCalled` | `ListenerSkipped` |
| `BadResult` | The connection ends. `DiscordWebSocket.wait_for` has a second function of the app, which makes the result. Its error wasn't caught. | `gateway.py:664` | That function raises | `EveryWaiterAsked` | `BadResult` |

`DiscordWebSocket.wait_for` has `OwnCancel`, `BadAnswer`, `CancelledAnswer`, `JoinsEvent` and `EndedKept`, too. The library
itself doesn't use it. It has no `NestedEvent`, because `received_message` is a coroutine, which a check can't run.

## Fixes

- `OwnCancel`, `BadAnswer`, `CancelledAnswer`, `BadResult`: everything that a check can raise, including the truth value of
  its answer, ends the wait that it belongs to. If that is over already, the error is logged. A `CancelledError` cancels the
  wait, a `StopIteration` becomes a `RuntimeError`, as in a coroutine. `KeyboardInterrupt` and `SystemExit` still end the
  program.
- `NestedEvent`, `JoinsEvent`: `dispatch` asks those who waited when it began, except for waits that have ended since.
- `EndedKept`: the future of each wait has a callback that removes the wait. Waits are in a dictionary, so this doesn't get
  slower with their number.
- `NeverStarted`: a coroutine that never ran can't clean up. The client has a weak reference to it, and when it is gone,
  the event loop cancels the future. While the app keeps the cancelled task, it also keeps the coroutine, and the wait.
- `ClosedLoop`: if the loop of a wait is closed when its check says yes or raises, the wait is forgotten, and its future is
  left alone.
- `ClosedKept`: when the client gets a new event loop, it forgets waits whose loop is closed. All others stay, so that a
  wait can span `close()` and `clear()`.
- `ListenerSkipped`: `dispatch` calls those who were listeners when it began to call them.

### What users of the library notice

- A `wait_for` that is called inside of a check gets the next event. It got the one that was being checked.
- A wait that got an inner event is not asked about the outer one any more.
- With `asyncio.eager_task_factory`, a listener that another one adds during an event doesn't get this event any more, and
  one that another one removes during an event now gets it. Both are so without eager tasks, too.

### What it costs

An event costs the same as before, whether nobody waits or 10,000 tasks do: the differences are smaller than those between two
runs. If many waits begin and end together, each costs 3 to 4 µs more, once. For a single one the runs differ too much to
tell. Each takes 367 bytes more while it lasts. That is the price for forgetting a wait when it is over, and for noticing one
that never started.

| Nanoseconds, fastest run (median) | Before | After |
| --- | --- | --- |
| `Client.dispatch`, nobody waits | 940 (1,051) | 891 (989) |
| 1 task waits, its check says no | 1,539 (1,659) | 1,354 (1,429) |
| 1,000 tasks | 98,385 (102,408) | 93,470 (109,218) |
| 10,000 tasks | 1,026,500 (1,073,925) | 976,800 (1,007,950) |
| `Bot.dispatch`, nobody waits | 1,645 (1,825) | 1,531 (1,655) |
| 1 task | 2,166 (2,407) | 2,019 (2,122) |
| 1,000 tasks | 101,830 (105,380) | 91,995 (104,018) |
| 10,000 tasks | 1,069,300 (1,205,100) | 826,750 (976,675) |
| Wait for an event and get it, alone | 15,800 (21,200) | 17,100 (18,400) |
| The same, each of 1,000 tasks at once | 7,765 (7,873) | 11,340 (11,638) |
| The same, each of 10,000 | 10,261 (11,006) | 13,712 (14,618) |
| Wait and time out, each of 10,000 | 16,431 (17,733) | 20,217 (21,579) |

| Bytes | Before | After |
| --- | --- | --- |
| A wait with its task | 1,057 | 1,424 |
| The same without a `check` | 1,225 | 1,592 |

Measured with Python 3.14 against commit `13379c08`, in turns on the same PC: 10 runs each for none or one waiting task, 4 for the
others.

## Properties

| Property | Meaning |
| --- | --- |
| `EveryWaiterAsked` | When `dispatch` is over, every check of a task that still waits has been called with the event. No check keeps an event from others. |
| `EveryEventHandled` | The event also reaches the handler. For the connection: it goes on reading. |
| `OnlyNewEvents` | A wait gets no event from before it. The docstring of `wait_for` says so. |
| `AskedOnce` | A check is called at most once for an event. |
| `EndedNotAsked` | A check isn't called once its wait is over. |
| `OutcomeIsTrue` | A wait returns the first event that its check said yes to. It ends in another way only after an error, a cancellation or a timeout. |
| `StaysListed` | A task that waits is never forgotten, also while the client is closed. |
| `EveryListenerCalled` | Everybody who is a listener when the listeners are called gets the event. |
| `Served` (liveness) | A wait whose check said yes ends. |
| `EndedNotKept` (liveness) | A wait that is over is forgotten. Waits in an event loop that the client has left, or that is closed, are not meant. |
| `ClosedNotKept` | When the client is opened again, it forgets the waits whose event loop is closed. |

Every property is violated in at least one config below.

Fairness: a check ends, the event loop runs what is ready, and a client that was closed is opened again. Nothing assumes that
an event comes, that the app cancels anything, or that an event loop runs that the client has left.

## Configs

From this folder, with Java and `tla2tools.jar`:

```
java -cp tla2tools.jar tlc2.TLC -config EventWaiters.cfg EventWaiters.tla   # one config
python run_all.py "java -cp tla2tools.jar tlc2.TLC -workers 4"              # all, compared with the expected results
```

The times are with 4 workers. State counts of failing configs vary between runs, because TLC stops at the first error.

| Config | Expected and actual result | Distinct states | Time |
| --- | --- | --- | --- |
| `EventWaiters` | no error | 138,215 | 35 s |
| `ThreeWaiters` | no error | 5,005,888 | 2 min 44 s |
| `Deep` | no error | 527,659 | 19 s |
| `Reopened` | no error | 1,976,089 | 7 min 5 s |
| `EagerListeners` | no error | 94,400 | 19 s |
| `Socket` | no error | 118,381 | 27 s |
| `SocketThreeWaiters` | no error | 4,132,257 | 2 min 3 s |
| `AsWritten` | `EveryEventHandled` violated | 362 | 6 s |
| `SocketAsWritten` | `EveryEventHandled` violated | 86 | 6 s |
| `OwnCancel` | `EveryWaiterAsked` violated | 3,932 | 6 s |
| `OwnCancelHandlers` | `EveryEventHandled` violated | 1,921 | 6 s |
| `BadAnswer` | `EveryWaiterAsked` violated | 531 | 6 s |
| `CancelledAnswer` | `EveryWaiterAsked` violated | 610 | 6 s |
| `NestedEvent` | `StaysListed` violated | 36,133 | 6 s |
| `NestedEventHandlers` | `EveryEventHandled` violated | 36,760 | 6 s |
| `JoinsEvent` | `OnlyNewEvents` violated | 1,854 | 6 s |
| `EndedKept` | `EndedNotKept` violated | 4,241 | 6 s |
| `NeverStarted` | `EndedNotKept` violated | 7,445 | 6 s |
| `ClosedLoop` | `EveryWaiterAsked` violated | 5,989 | 6 s |
| `ClosedKept` | `ClosedNotKept` violated | 315 | 6 s |
| `ListenerSkipped` | `EveryListenerCalled` violated | 370 | 6 s |
| `BadResult` | `EveryWaiterAsked` violated | 337 | 6 s |
| `MutantAsksEnded` | `EndedNotAsked` violated | 236 | 6 s |
| `MutantAsksTwice` | `AskedOnce` violated | 80 | 6 s |
| `MutantForgetsAll` | `StaysListed` violated | 170 | 6 s |
| `MutantCloseDrops` | `StaysListed` violated | 45 | 6 s |
| `MutantReopenDrops` | `StaysListed` violated | 108 | 6 s |
| `MutantServesLate` | `OutcomeIsTrue` violated | 604 | 6 s |
| `MutantNoWakeUp` | `Served` violated | 120 | 6 s |

`Mutant*` is the fixed design with a mistake made on purpose, for properties that no bug here violates alone. `NestedEvent`
leaves two other bugs in: the fix of either would hide it. Every action is taken in at least one of the configs that pass.

The bounds: every bug needs at most three waits and two events. `ThreeWaiters`, `Deep` and `SocketThreeWaiters` go one step
further and find nothing new.

## Tests

From the repository root:

```
python -m pytest tests/test_event_waiters.py tests/test_event_waiters_model.py
```

- `tests/test_event_waiters.py` has a section for each bug.
- `tests/test_event_waiters_model.py` takes every step of the model in the library and compares the two after each: who waits,
  how each future, task and wait ended, which checks run, and which events were handled. The states and steps are in
  `waiters.graph`, for two waits and two events that can be inside each other. `graph.py` makes the file with TLC. The event
  loop of the test runs one callback at a time, the one that the step is about, so it takes orders that are rare otherwise.
  This part has no timeouts, listeners, closing, or `DiscordWebSocket`.

## Known limits

| Limit | Why no fix |
| --- | --- |
| A wait whose task was cancelled before its first step stays as long as the app keeps the task. | Python tells nobody that the coroutine will never run. |
| A future of `DiscordWebSocket.wait_for` that nobody awaits waits until its event comes. | It can't be told from one that somebody will await later. |
| A check that always dispatches its own event ends with a `RecursionError` in that wait. | That is what the app asked for. |
| A listener that another one removes during an event still gets this event. | As without `eager_task_factory`. |
| If an event loop is closed after the client went on in another one, a wait in it stays until its check says yes, or until the client gets its next loop. If it had ended just before, and its callback had not run, only the latter helps. | A closed loop tells nobody. Asking the loop of every wait at every event would take 60 ns for each, and `dispatch` takes 100 ns for each now. No event is lost. |

## Looked like bugs, but aren't

- `close()` and `clear()` leave waits alone. The documentation doesn't say that they end, and an app can wait for an event
  across a reopening. `asyncio.run` and `Client.run` cancel the tasks at the end.
- `utils.sane_wait_for` doesn't cancel what hasn't finished when its time is over. Nothing in the library calls it.

## Left out

- What a handler does after it has started. `Client._run_event` catches its errors.
- Waits for events of different names. The client has a dictionary for each name. The connection has one for all names, and
  passes over the other names.
- A `check` that raises `KeyboardInterrupt` or `SystemExit`. Tests show that these get out of `dispatch`.
- Timeouts before Python 3.12. There `asyncio.wait_for` cancels the future only when the task runs next, so the check can
  still be called in between, and the task then returns that event.
- Other threads. `dispatch` and `wait_for` belong to the thread of the event loop.
