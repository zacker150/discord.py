# Command concurrency and cooldowns

Two TLA+ models of how the library limits the use of a command:

- `CommandConcurrency.tla`: `@commands.max_concurrency(number, per, wait=...)`. At most `number` invocations with the
  same key (the same guild, user, role, ...) run at once. With `wait=False` a further one is refused. With `wait=True` it
  waits.
- `CommandCooldown.tla`: `@commands.cooldown`, `@commands.dynamic_cooldown` and their `app_commands.checks` versions. A
  key has `rate` uses, then has to wait until `per` seconds after the first of them.

They are separate because they share no state. The cooldown code only runs while a slot is held, and it can fail there.
The first model has that failure.

TLC, the model checker, tries every order in which the steps can happen and checks the properties below in every state.
`Fixed` in a config is the set of bugs that are treated as fixed. With `Fixed = {}` a model describes the code as written.

## What is modeled

An invocation of a command goes through these steps. Each can be interleaved with other invocations, and can fail or be
cancelled.

1. Checks run (`Command.can_run`).
2. `Command.prepare` acquires a slot from `MaxConcurrency`. It maps the key to a `_Semaphore` with a counter and a queue
   of futures. The entry is created on first use and deleted when nobody uses it. Waiting has two parts: the future is
   pending, and later it has a result (or is cancelled) but the coroutine has not run yet.
3. With the slot held: cooldown, converters and `before_invoke` hooks. If one fails, `prepare` releases the slot.
4. The callback runs. Then the slot is released, then the `after_invoke` hooks run.

Slash invocations of hybrid commands (`HybridAppCommand._invoke_with_namespace`) use the same `prepare`, but have their own
error handling and their own release.

A cooldown is measured with the time a message was *sent*, by Discord's clock. Messages can be handled later and in another
order, because checks, converters and `wait=True` take time. The model has the clock, a local clock that may be ahead,
messages with their time, and the cache of buckets. For `dynamic_cooldown`, the function can give each message another
length, or `None` for no cooldown. The model also has the calls that clean up the cache: `is_on_cooldown`,
`get_cooldown_retry_after` and `reset_cooldown`.

Both models have several instances of a cog, for example one in each of two bots. Each has its own copy of the command.

## Properties

| Property | Meaning |
| --- | --- |
| `LimitRespected` | At most `number` invocations of a command with the same key run at once. |
| `SlotsAccounted` | Free slots plus held slots are always `number`: each slot is given back exactly once. |
| `RefusedOnlyWhenFull` | With `wait=False`, a command counts as full only while `number` invocations of it with that key run. |
| `NoLostWakeup` | If somebody waits, every free slot already has a woken waiter on its way. |
| `NoIdleEntry` | The mapping has an entry only while an invocation uses it. |
| `EveryInvocationEnds` | Liveness: every invocation ends, so nobody waits forever. |
| `WokenWaiterRuns` | A waiter whose turn has come runs or is cancelled. It never goes back to the end of the queue. This is not promised by the docs. It is a property of the fix for `WaiterStarves`, so only configs with that fix check it. |
| `CooldownRespected` | While a cooldown window runs, at most `rate` uses are accepted. |
| `RefusedForAReason` | A message is refused only if it was sent before the end of a window of the same command and key. |
| `EveryMessageDecided` | Liveness: every message is accepted, refused or aborted. |

A cooldown is a fixed window, not a sliding one. With `rate` 2, one use at the end of a window and two in the next can be
close together. That is not counted as a bug.

## Bugs

All are in the current code, and each has a script in `repro/` that shows it with the real library.

| Name | What happens | Where (in `discord/`) | Trigger | Property | Config |
| --- | --- | --- | --- | --- | --- |
| `DeletedWhileWoken` | The limit stops working. `release` deletes the mapping entry when the queue looks empty, but the last waiter was just taken off the queue and is about to run. The next invocation gets a new semaphore and runs beside it. | `ext/commands/cooldowns.py:284` | `wait=True`; the last waiter gets its turn; another invocation arrives at any time while it runs. | `LimitRespected` | `DeletedWhileWoken.cfg` |
| `ExtraRelease` | A slash invocation that fails before its callback releases a slot that it does not hold. A refused user frees the slot of the running one, so the next user gets in. | `ext/commands/hybrid.py:531` | A hybrid command used as a slash command. The limit is reached, or a check, converter, cooldown or `before_invoke` fails while another invocation runs. | `LimitRespected` | `ExtraRelease.cfg` |
| `KeyRecomputed` | The key is computed again at release. If it changed, the old key's slot is never given back: with `number=1` the command is refused, or waits, forever for that key. Or it frees another invocation's slot, and too many run. | `ext/commands/cooldowns.py:274` | While the command runs: with `BucketType.role` the member's top role changes, or with `BucketType.category` the channel moves or a thread's parent channel leaves the cache (then the key raises). | `RefusedOnlyWhenFull`, `LimitRespected`, `EveryInvocationEnds` | `KeyRecomputed.cfg`, `KeyRecomputedLimit.cfg`, `KeyRecomputedHangs.cfg` |
| `SharedLimiter` | Instances of one cog limit each other, for example in two bots in one process. One bot refuses a command although nothing runs there. | `ext/commands/core.py:633`, `core.py:635`, `ext/commands/cooldowns.py:101`, `app_commands/checks.py:374` | Two instances of a cog class. `max_concurrency` or a per-key cooldown below `@command`, or a global cooldown or an `app_commands.checks` cooldown in any place. | `RefusedOnlyWhenFull`, `RefusedForAReason` | `SharedLimiter.cfg`, `SharedCooldown.cfg` |
| `WaiterStarves` | A waiter can wait forever while others keep running. A woken waiter competes for its slot. If a newcomer takes it first, the waiter goes to the end of the queue, and this can repeat without end. | `ext/commands/cooldowns.py:216` | `wait=True`; messages keep arriving in the event loop iteration in which a slot is released. | `EveryInvocationEnds` | `WaiterStarves.cfg` |
| `LastGoesBack` | A running cooldown is forgotten. Handling an older message sets the bucket's `_last` back, so the cache cleanup thinks that the bucket is expired. | `app_commands/checks.py:162` | An older message of the same key is handled after a newer one, for example after a slow check, or after waiting in another channel's queue. | `CooldownRespected` | `LastGoesBack.cfg` |
| `QueryClock` | Asking about a cooldown ends it, also for other keys. `is_on_cooldown`, `get_cooldown_retry_after` and `reset_cooldown` clean up the cache with the local clock, but buckets have Discord's time. | `ext/commands/core.py:1001`, `1021`, `1046` | The local clock is ahead. The last part of the cooldown, as long as the difference, is lost. | `CooldownRespected` | `QueryClock.cfg` |
| `ExpiryBoundary` | All messages sent exactly `per` seconds after the window began are accepted. `update_rate_limit` returns 0.0 for them, and `if retry_after:` takes that for "accepted". | `ext/commands/core.py:954` | Equal times, to the millisecond. `ext.commands` only: `app_commands` compares with `None`. | `CooldownRespected` | `ExpiryBoundary.cfg` |
| `FactoryRace` | Simultaneous uses each get a cooldown of their own, so all are accepted. | `app_commands/checks.py:392` | `app_commands.checks.dynamic_cooldown` with a coroutine that really waits. | `CooldownRespected` | `FactoryRace.cfg` |
| `StaleBucket` | A use gets the length of an old, expired cooldown instead of its own. If the old one was shorter, the next use is accepted too early. | `app_commands/checks.py:389` | `app_commands.checks.dynamic_cooldown` with a `key` coroutine that really waits, and lengths that differ. | `CooldownRespected` | `StaleBucket.cfg` |
| `CancelledWaiterLeaks` | An entry nobody uses stays in the mapping until the key is used again. | `ext/commands/cooldowns.py:267` | `wait=True`; a waiter is cancelled after it was woken and before it runs, and all others in the queue are cancelled too. | `NoIdleEntry` | `CancelledWaiterLeaks.cfg` |

### Is `SharedLimiter` deliberate?

Nothing says so, and the history points the other way.

- Until 2021 each copy of a command made its own `CooldownMapping`, also with the decorator below `@command`. Commit
  `f2d5ab6f` ("Provide a dynamic cooldown system") put the mapping on the function instead. Since then the copies share it.
  The commit does not mention this.
- `bf84c633` added `max_concurrency` together with code that copies it for each copy of the command. The code does nothing
  if the decorator is below `@command`, because both copies then have the same object.
- `9827d6ee` is called "Fix issue with decorator order with checks and cooldowns". So the order was not meant to matter.
- The docs call `BucketType.default` "global", but do not say what happens with several bots. No test covers it.

### Fixes, as modeled

`fixes.patch` has all of them as Python. It is a prototype, not a change to the library.

- `DeletedWhileWoken`: keep the entry while anybody is inside `_Semaphore.acquire`, woken waiters included. The
  `WaiterStarves` fix does this as well, so it is enough to do that one.
- `WaiterStarves`: `release` hands the slot to the first pending waiter and leaves `value` alone. `value` grows only if
  nobody waits. A waiter that is cancelled after it got the slot calls `release`.
- `CancelledWaiterLeaks`: when `_Semaphore.acquire` raises, `MaxConcurrency` deletes the entry if all slots are free and
  the entry is still this semaphore.
- `KeyRecomputed`: `prepare` keeps the limiter and the key in local variables. It publishes them on the context only after
  the `before_invoke` hooks succeeded. The release code takes them from the context before the callback starts. So a hook or
  callback that invokes another command with the same context cannot mix them up. The public
  `MaxConcurrency.acquire(message)` and `release(message)` stay, as wrappers around private methods that take the key.
- `ExtraRelease`: `_invoke_with_namespace` releases only what `prepare` published. If `prepare` raised, that is nothing.
- `SharedLimiter`: copying a command always copies its limiter and its cooldown, and the copy of a `CooldownMapping`
  shares no `Cooldown`. Text and slash use of a hybrid command go through one command object, so they still share.
  `app_commands.checks` adds the command to the key.
- `LastGoesBack`: `self._last = max(self._last, current)`.
- `QueryClock`: pass the message's time to `get_bucket` in all three methods.
- `ExpiryBoundary`: `if retry_after is not None:`.
- `StaleBucket` and `FactoryRace`: after `key` and again after the factory, use an entry only if it exists and is not
  expired. If the factory returned `None`, there is no cooldown, whatever the cache has.
  A plain `mapping.setdefault` is not enough: it can keep an entry that expired while the factory was awaited.

With the patch, none of the bug scripts shows its bug, `must_hold.py` and `not_bugs.py` still pass, and so do the 416 tests
of the library.

Two effects of the patch that users can see:

- A message sent exactly at the end of a cooldown is refused with a `retry_after` of 0.0. `app_commands` does this today.
- One `app_commands.checks.cooldown(...)` object that is applied to several commands no longer gives them a common cooldown.
  The docs only speak of a cooldown for "a command".

## Looked like bugs, but aren't

`repro/not_bugs.py` shows the first three.

- **Cancelling a woken waiter** does not lose the wake-up. The `except` block in `_Semaphore.acquire` wakes the next one.
- **Text and slash use of a hybrid command** in a cog, also in groups, share one limit. The copies are linked correctly.
- **A message sent during a cooldown is refused, even if the cooldown is over when its turn comes** (`wait=True`). Cooldowns
  are measured with message times on purpose. The reported `retry_after` counts from the time the message was sent.
- **Waiters that do not run in the order they came.** The docs only say that the command waits "for the queue to be over".
  The bug is that a waiter can wait forever.
- **A group and its subcommand** never hold slots at the same time. `Group.invoke` releases the group's slot before it
  invokes the subcommand. Nothing between `prepare` and the callback can suspend or raise. So each is a separate
  invocation in the model.
- **`Context.invoke` and `reinvoke`** ignore the limit and the cooldown. The docs say so for cooldowns, and that they call
  the callback directly. They acquire nothing and release nothing.
- **The slot is released before the `after_invoke` hooks.** The limit is about running the command.
- **The cleanup uses the message time of any key.** It can drop a bucket that an older, still unhandled message would have
  been refused by. By then the cooldown is over by the clock, so a message sent now would be accepted too.

## Configs

Each bug config leaves out only the fix for that bug, and fixes that hide it. `DeletedWhileWoken.cfg` also leaves out
`WaiterStarves`, because handing the slot over fixes both.

State counts of failing configs vary a little between runs, because TLC stops at the first violation that a worker finds.
Times are TLC's own, with 2 workers on a busy PC.

| Config | Bounds | Expected result | Distinct states | Time |
| --- | --- | --- | --- | --- |
| `CommandConcurrency.cfg` | 3 tasks, 1 instance, 2 keys, `number` 1 and 2, both `wait` values | no error | 78,430 | 44 s |
| `FourTasks.cfg` | 4 tasks, 1 instance, 1 key, otherwise the same | no error | 183,356 | 2 min 1 s |
| `TwoInstances.cfg` | 3 tasks, 2 instances, 1 key, otherwise the same | no error | 78,430 | 41 s |
| `CommandCooldown.cfg` | 3 messages, 2 instances, 1 key, `rate` 1 and 2, clocks equal or 3 ticks apart, both APIs | no error | 377,360 | 2 min 59 s |
| `CooldownRateTwo.cfg` | 4 messages, 1 instance, `rate` 2, otherwise the same, safety only | no error | 124,842 | 11 s |
| `CooldownDynamic.cfg` | 3 messages, 1 instance, `rate` 1, the factory returns `None`, 1 or 3 ticks, safety only | no error | 426,996 | 22 s |
| `AsWritten.cfg` | 3 tasks, 1 instance, 2 keys, nothing fixed | fails (first found: `SlotsAccounted`) | 134 | 2 s |
| `DeletedWhileWoken.cfg` | 3 tasks, 2 keys | fails `LimitRespected` | 7,544 | 4 s |
| `ExtraRelease.cfg` | 3 tasks, 2 keys | fails `LimitRespected` | 4,072 | 3 s |
| `KeyRecomputed.cfg` | 3 tasks, 2 keys | fails `RefusedOnlyWhenFull` | 134 | 2 s |
| `KeyRecomputedLimit.cfg` | 3 tasks, 2 keys | fails `LimitRespected` | 7,397 | 3 s |
| `KeyRecomputedHangs.cfg` | 2 tasks, 2 keys, `wait=True` | fails `EveryInvocationEnds` | 10,773 | 5 s |
| `WaiterStarves.cfg` | 3 tasks, 1 key, `wait=True` | fails `EveryInvocationEnds` | 723 | 3 s |
| `CancelledWaiterLeaks.cfg` | 3 tasks, 2 keys | fails `NoIdleEntry` | 2,129 | 2 s |
| `SharedLimiter.cfg` | 3 tasks, 2 instances, 1 key | fails `RefusedOnlyWhenFull` | 52 | 1 s |
| `CooldownAsWritten.cfg` | 3 messages, 2 instances, nothing fixed | fails (first found: `RefusedForAReason`) | 641 | 2 s |
| `LastGoesBack.cfg` | 3 messages, 2 instances | fails `CooldownRespected` | 35,429 | 4 s |
| `FactoryRace.cfg` | 3 messages, 2 instances | fails `CooldownRespected` | 27,304 | 3 s |
| `StaleBucket.cfg` | 3 messages, 1 instance, the factory returns `None`, 1 or 3 ticks | fails `CooldownRespected` | 207,626 | 11 s |
| `ExpiryBoundary.cfg` | 3 messages, 2 instances | fails `CooldownRespected` | 3,788 | 2 s |
| `QueryClock.cfg` | 3 messages, 2 instances, local clock 3 ticks ahead | fails `CooldownRespected` | 1,646 | 2 s |
| `SharedCooldown.cfg` | 3 messages, 2 instances | fails `RefusedForAReason` | 388 | 2 s |

### Commands

Run them in this folder. They need Java, `tla2tools.jar` and Python.

```
java -XX:+UseParallelGC -cp tla2tools.jar tlc2.TLC -lncheck final -coverage 1 -config CommandConcurrency.cfg CommandConcurrency.tla
java -XX:+UseParallelGC -cp tla2tools.jar tlc2.TLC -lncheck final -coverage 1 -config CommandCooldown.cfg CommandCooldown.tla

python run_all.py "java -XX:+UseParallelGC -cp tla2tools.jar tlc2.TLC"      # all configs, one after another
python mutations.py "java -XX:+UseParallelGC -cp tla2tools.jar tlc2.TLC"    # can the properties fail?
python repro/run_all.py                                                     # with the library installed; no network
```

To see the fixes: apply `fixes.patch` to a copy of the repository, and run `repro/run_all.py` with that copy in
`PYTHONPATH`.

### Is the model empty or too small?

- `-coverage 1` shows that every action is taken, in both models.
- `mutations.py` breaks a model in one place and checks that the right property notices. It covers `SlotsAccounted`,
  `NoLostWakeup`, `EveryInvocationEnds`, `CooldownRespected` with `rate` 2, `RefusedForAReason`, and the plain `setdefault`.
  `EveryMessageDecided` and `WokenWaiterRuns` are not covered.
- Three tasks are one that holds a slot, one that waits and one that arrives. Every bug found needs at most three. With
  `number` 2, two holders and two waiters need four tasks. `FourTasks.cfg` has them and finds nothing new. Tasks repeat
  without end, so runs are not bounded in length.
- Two keys are enough for "release under another key", and two instances for "limited by another instance". Once the limiters
  are separate, an instance is like a further key. That is why `TwoInstances.cfg` has as many states as
  `CommandConcurrency.cfg`.
- Three messages show each cooldown bug with `rate` 1. With `rate` 2, `LastGoesBack` needs four: two uses, a late older
  message, and one more use. `CooldownRateTwo.cfg` has them.
- The clock runs for 4 or 5 ticks and `per` is 2 ticks, or 1 and 3 for `dynamic_cooldown`. So one window can end and
  another one begin. A local clock that is 3 ticks ahead makes every bucket look expired after a query.

## Assumptions that TLC does not check

- User code ends in the end: checks, converters, hooks, callbacks and error handlers. Without this, a callback that never
  returns keeps its slot forever, and that is the user's bug. Arrivals, failures, cancellations and key changes are never
  assumed to happen.
- An invocation that can continue does continue (weak fairness for each task). asyncio gives this.
- Everything runs on one event loop thread. An action is the code between two awaits that really suspend.
  `MaxConcurrency.release` is a coroutine, but never suspends.
- The model allows any number of steps between waking a waiter and running it. In asyncio it is at most about one loop
  iteration. So the model has more orders than reality. That is why each bug was also reproduced in the library.
- Discord's clock never goes back.

## Left out

- `after_invoke` hooks and error handlers do nothing in the model except take time.
- Nested invocations with the same context. The model has one invocation per task. `repro/must_hold.py` checks them.
- Cooldown keys that change: each use computes its key once, so nothing has to match later.
- A local clock that is behind. The cleanup then only keeps buckets longer.
- One limiter object that the user gives to several commands, for example with `command_attrs`. They share it on purpose.
- Changing `max_concurrency` while the command runs (`Command.update`, or replacing the private attribute).
- A callback that invokes its own command with `Command.invoke` while it holds the slot. With `wait=True` and `number=1` it
  waits for itself, like any lock that is not reentrant.
- Buckets that no later use cleans up. The cache is cleaned only when the command is used, so entries stay until then.
