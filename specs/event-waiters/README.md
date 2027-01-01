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
`426b4a3f`, and one more in the class for the connection, which has a `wait_for` of its own. Three more are in commit `42bdac57`,
which has the fixes of all these. They are about `close()`, `clear()` and the next start of the client.

## What is modeled

| Part of the model | Code |
| --- | --- |
| `Register`, `Start`, `Wake`, `Interrupt` (`Cancel` and `TimeOut`) | `Client.wait_for`, and the task that awaits it |
| `Forget`, `Collected` | How a wait that is over leaves `Client._listeners` |
| `Dispatch`, `Visit`, `Answer`, `AfterLoop` | The first half of `Client.dispatch`. While a check runs (`phase = "check"`), the app can take any other step, also another `Dispatch`. `stack` has the calls that have not returned yet. |
| `NextListener`, `BodyEnds`, `RemoveListener` | `BotBase.dispatch` with `asyncio.eager_task_factory`, which runs a new task at once, up to its first `await` |
| `Close`, `Clear`, `SetUp` | `Client.close`, `Client.clear`, and the next `login()` or `async with client`. Waits can begin between any two of them. |
| `NextLoop` | The program goes on in another event loop, before or after `clear()`. `client.loop` is still the old one. That one can be closed (`shut`), or was left without closing it. |
| `ReadyStart`, `BecomesReady` | `Client.wait_until_ready`, and the `asyncio.Event` that it waits for |
| `ClearCache`, `Returns` | `clear()` while the client is connected, also in a check. After `dispatch`, the library takes a deleted message out of its cache. |
| `LoopCloses`, `LeftLoopCloses` | The end of an event loop, before or after the client goes on in another one |
| The same with `Socket = TRUE` | `DiscordWebSocket.wait_for` and `received_message` in `gateway.py`. First the client handles the message (`phase = "parser"`), then `ParserEnds` takes the list of those who wait at the socket. |

A check ends in one of these ways: yes, no, an error, `CancelledError`, or an answer without a truth value, such as the
comparison of two numpy arrays.

The constant `Fixed` lists the bugs treated as fixed. Empty means commit `426b4a3f`, and the first eleven mean `42bdac57`. All
fourteen mean all fixes. The library has the fix of each bug that has a section in `tests/test_event_waiters.py`.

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

These are in commit `42bdac57`, and line numbers are those of that commit:

| Name | What happens | Where (in `discord/`) | Trigger | Property violated | Config |
| --- | --- | --- | --- | --- | --- |
| `ClearInCheck` | `ValueError: deque.remove(x): x not in deque` gets out of the code that handles the deletion, and `Client.start` ends with it. The bot is offline. | `state.py:915`, `929` | A check of a wait for the deletion of a message calls `client.clear()`, and the message is in the cache | `ConnectionGoesOn` | `ClearInCheck` |
| `OldLoop` | The client still has the event loop of its last opening. `wait_for` raises a `RuntimeError` about a different loop. `wait_until_ready` raises it too if a task has waited for the same `asyncio.Event` in the old loop, and otherwise waits forever, because the login replaces the event. A `dispatch` for a handler raises `RuntimeError: Event loop is closed`. | `client.py:588`, `667`, `966`, `1379`, `2211` | The client was closed, and is used in another event loop. A wait begins there before `login()` or `async with client`, and the old event loop is closed, as after `asyncio.run`. | `OutcomeIsTrue`, `ReadyAccepted`, `ReadyServed` | `OldLoop`, `OldLoopReady`, `OldLoopReadyLost` |
| `ClosedWait` | `Client.wait_for` raises an `AttributeError` about `create_future`. `AutoShardedClient.wait_for` accepts the call, and no event comes. | `client.py:2211` | `wait_for` on a client that is closed, before `clear()` | `ClosedRefuses` | `ClosedWait` |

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
- `ClearInCheck`: the library takes the message out of the cache in which it has found it, not out of the one that `clear()` has
  made since. It keeps a list of its own of the deleted messages, because checks get the other one and can change it. Its own
  list decides what leaves the cache. `bulk_message_delete` has the list that checks can change, and isn't dispatched if that is
  empty or if no deleted message was in the cache.
- `OldLoop`: `wait_for`, `wait_until_ready` and `dispatch` look whether the client is between two openings and another event loop
  runs. If the client's own loop is closed, the client goes to the running one at once, as `login()` would do later. Otherwise it
  stays: its loop can run in another thread, or go on later, and tasks there can wait for the client.
- `ClosedWait`: both clients refuse `wait_for` with a `ClientException` once `close()` is done. While it cleans up, waits can
  still begin, because the bot's own clean-up code may need them.

### What users of the library notice

- A `wait_for` that is called inside of a check gets the next event. It got the one that was being checked.
- A wait that got an inner event is not asked about the outer one any more.
- `AutoShardedClient.wait_for` on a closed client raises, as `Client.wait_for` did. The error says what to do.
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
| `ConnectionGoesOn` | What the library does with the event of Discord after `dispatch` doesn't fail either. |
| `OnlyNewEvents` | A wait gets no event from before it. The docstring of `wait_for` says so. For the socket, an event is there when it begins to ask its own waiters. |
| `OnlyNewMessages` | The same for the socket, but from the moment the message arrives. It does **not** hold, see "Known limits". |
| `AskedOnce` | A check is called at most once for an event. |
| `EndedNotAsked` | A check isn't called once its wait is over. |
| `OutcomeIsTrue` | A wait returns the first event that its check said yes to. It ends in another way only after an error, a cancellation or a timeout. |
| `StaysListed` | A task that waits is never forgotten, also while the client is closed. |
| `EveryListenerCalled` | Everybody who is a listener when the listeners are called gets the event. |
| `ReadyAccepted` | `wait_until_ready` doesn't raise because of an old event loop that is closed. |
| `ReadyServed` (liveness) | A task that waits until the client is ready gets there, also if it began before the login. Tasks in an event loop that the program has left are not meant. |
| `ClosedRefuses` | No `wait_for` begins while the client is closed. |
| `Served` (liveness) | A wait whose check said yes ends. |
| `EndedNotKept` (liveness) | A wait that is over is forgotten. Waits in an event loop that the client has left, or that is closed, are not meant. |
| `ClosedNotKept` | When the client is opened again, it forgets the waits whose event loop is closed. |

`OutcomeIsTrue`, `ReadyAccepted`, `ReadyServed` and `EndedNotKept` promise nothing for waits in `apart`, see "Known limits".

Every property is violated in at least one config below.

Fairness: a check ends, the event loop runs what is ready, and a client that was closed is opened again and gets ready. Nothing assumes that
an event comes, that the app cancels anything, or that an event loop runs that the client has left.

## Configs

From this folder, with Java and `tla2tools.jar`:

```
java -cp tla2tools.jar tlc2.TLC -config EventWaiters.cfg EventWaiters.tla   # one config
python run_all.py "java -cp tla2tools.jar tlc2.TLC -workers 4"              # all, compared with the expected results
```

The times are with 4 workers, on a PC that was busy with other work. State counts of failing configs vary between runs, because TLC stops at the first error.

| Config | Expected and actual result | Distinct states | Time |
| --- | --- | --- | --- |
| `EventWaiters` | no error | 138,215 | 3 min 44 s |
| `ThreeWaiters` | no error | 5,005,888 | 5 min 13 s |
| `Deep` | no error | 527,659 | 43 s |
| `Reopened` | no error, safety only | 7,659,857 | 8 min 15 s |
| `ReopenedLive` | no error | 944,228 | 12 min 36 s |
| `Restarted` | no error | 530,479 | 8 min 4 s |
| `Cleared` | no error | 1,040,480 | 1 min 23 s |
| `EagerListeners` | no error | 94,400 | 1 min 53 s |
| `Socket` | no error | 512,194 | 9 min 53 s |
| `SocketThreeWaiters` | no error | 31,609,826 | 54 min 58 s |
| `AsWritten` | `EveryEventHandled` violated | 312 | 5 s |
| `SocketAsWritten` | `EveryEventHandled` violated | 133 | 7 s |
| `OwnCancel` | `EveryWaiterAsked` violated | 4,049 | 5 s |
| `OwnCancelHandlers` | `EveryEventHandled` violated | 2,675 | 5 s |
| `BadAnswer` | `EveryWaiterAsked` violated | 632 | 4 s |
| `CancelledAnswer` | `EveryWaiterAsked` violated | 504 | 4 s |
| `NestedEvent` | `StaysListed` violated | 26,757 | 6 s |
| `NestedEventHandlers` | `EveryEventHandled` violated | 32,561 | 6 s |
| `JoinsEvent` | `OnlyNewEvents` violated | 2,141 | 5 s |
| `EndedKept` | `EndedNotKept` violated | 4,241 | 12 s |
| `NeverStarted` | `EndedNotKept` violated | 7,445 | 12 s |
| `ClosedLoop` | `EveryWaiterAsked` violated | 10,382 | 6 s |
| `ClosedKept` | `ClosedNotKept` violated | 1,344 | 5 s |
| `ListenerSkipped` | `EveryListenerCalled` violated | 236 | 7 s |
| `BadResult` | `EveryWaiterAsked` violated | 914 | 3 s |
| `OldLoop` | `OutcomeIsTrue` violated | 90 | 6 s |
| `OldLoopReady` | `ReadyAccepted` violated | 850 | 6 s |
| `OldLoopReadyLost` | `ReadyServed` violated | 11,906 | 8 s |
| `ClosedWait` | `ClosedRefuses` violated | 415 | 4 s |
| `ClearInCheck` | `ConnectionGoesOn` violated | 148 | 8 s |
| `SocketOwnMessage` | `OnlyNewMessages` violated | 81 | 6 s |
| `MutantAsksEnded` | `EndedNotAsked` violated | 383 | 4 s |
| `MutantAsksTwice` | `AskedOnce` violated | 79 | 5 s |
| `MutantForgetsAll` | `StaysListed` violated | 129 | 5 s |
| `MutantCloseDrops` | `StaysListed` violated | 154 | 4 s |
| `MutantReopenDrops` | `StaysListed` violated | 156 | 5 s |
| `MutantServesLate` | `OutcomeIsTrue` violated | 337 | 4 s |
| `MutantNoWakeUp` | `Served` violated | 120 | 7 s |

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

`ClearInCheck` was also looked for in the rest of `state.py`: with 39 events, `clear()` ran inside of every `dispatch`, for both
clients. Only the two deletions failed.

## Known limits

| Limit | Why no fix |
| --- | --- |
| A wait whose task was cancelled before its first step stays as long as the app keeps the task. | Python tells nobody that the coroutine will never run. |
| A future of `DiscordWebSocket.wait_for` that nobody awaits waits until its event comes. | It can't be told from one that somebody will await later. |
| A call of `DiscordWebSocket.wait_for` can get the message that the library is handling (`OnlyNewMessages`). For this, a check of `Client.wait_for`, or a handler with `asyncio.eager_task_factory`, has to make the call while the client handles that message. | The socket asks those who wait when the client is done with the message. Nothing in the library calls this method, it isn't documented for users, and its docstring doesn't promise more. `Client.wait_for` has the documented promise, and keeps it. |
| A `wait_for` that is called outside of any event loop, after `clear()`, belongs to the last event loop. If the client then starts in another one, awaiting it raises a `RuntimeError`. | There is no loop to put it in. On a new client the same call raises an `AttributeError`. |
| If the client was closed and its event loop was left without closing it, a wait that begins in another loop before the next start raises a `RuntimeError`, or waits forever (`apart`). | The loop may go on later, with tasks that wait for the client. Nothing tells whether it will. |
| A check that always dispatches its own event ends with a `RecursionError` in that wait. | That is what the app asked for. |
| A listener that another one removes during an event still gets this event. | As without `eager_task_factory`. |
| If an event loop is closed after the client went on in another one, a wait in it stays until its check says yes, or until the client gets its next loop. If it had ended just before, and its callback had not run, only the latter helps. | A closed loop tells nobody. Asking the loop of every wait at every event would take 60 ns for each, and `dispatch` takes 100 ns for each now. No event is lost. |

## Looked like bugs, but aren't

- `close()` and `clear()` leave waits alone. The documentation doesn't say that they end, and an app can wait for an event
  across a reopening. `asyncio.run` and `Client.run` cancel the tasks at the end.
- `utils.sane_wait_for` doesn't cancel what hasn't finished when its time is over. Nothing in the library calls it.

## Left out

- What a handler does after it has started. `Client._run_event` catches its errors.
- That a deletion is dispatched under two names, `raw_message_delete` and `message_delete`, and only if the message is in the
  cache. The model takes every event of Discord for the deletion of a cached message, with one name.
- Waits for events of different names. The client has a dictionary for each name. The connection has one for all names, and
  passes over the other names.
- A `check` that raises `KeyboardInterrupt` or `SystemExit`. Tests show that these get out of `dispatch`.
- Timeouts before Python 3.12. There `asyncio.wait_for` cancels the future only when the task runs next, so the check can
  still be called in between, and the task then returns that event.
- Other threads. `dispatch` and `wait_for` belong to the thread of the event loop.
- The return to an event loop that was left without closing it. In the model the client never goes back, and no property is about
  tasks in a loop that was left. Only `test_a_loop_that_pauses_keeps_its_client`
  has this case: if the client left such a loop, too, the configs would still pass.
- What else `clear()` does to a connected client: it also resets the `asyncio.Event` of `wait_until_ready`. `ClearCache` changes
  only the cache, and no config has both `Readies` and `MaxClears`.
- `dispatch` as the third call that can take the client to another event loop, besides `wait_for` and `wait_until_ready`. Here it
  doesn't. Also, the library forgets waits of closed loops whenever the client goes to another loop, and the model only in
  `SetUp`.
- Liveness over a reopening with more than one event. `Reopened` has two waits and two events, but checks only safety.
  `ReopenedLive` and `Restarted` check liveness, with one event.
