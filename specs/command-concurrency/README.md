# Command concurrency and cooldowns

Two TLA+ models of how the commands extension limits the use of a command:

- `CommandConcurrency.tla`: `@commands.max_concurrency(number, per, wait=...)`. At most `number` invocations with the
  same key (the same guild, user, role, ...) run at once. With `wait=False` a further one is refused. With `wait=True` it
  queues.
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

A cooldown is measured with the time a message was *sent*. Messages can be handled later and in another order, because
checks, converters and `wait=True` take time. The model has the clock, messages with their time, the cache of buckets, and
the calls that also touch the cache (`is_on_cooldown`, `get_cooldown_retry_after`, `reset_cooldown`).

## Properties

| Property | Meaning |
| --- | --- |
| `LimitRespected` | At most `number` invocations with the same key run at once. |
| `SlotsAccounted` | Free slots plus held slots are always `number`: each slot is given back exactly once. |
| `RefusedOnlyWhenFull` | With `wait=False`, the command counts as full only while `number` invocations with that key run. |
| `NoLostWakeup` | If somebody waits, every free slot already has a woken waiter on its way. |
| `NoIdleEntry` | The mapping has an entry only while an invocation uses it. |
| `NoOvertaking` | A waiter whose turn has come runs (or is cancelled). It never goes back to the end of the queue. |
| `EveryInvocationEnds` | Liveness: every invocation ends, so nobody waits forever. |
| `CooldownRespected` | No use is accepted while the cooldown from earlier uses still runs. |
| `RefusedForAReason` | Nobody is refused unless an accepted use of the same key was sent at most `per` before, or later. |
| `EveryMessageDecided` | Liveness: every message is accepted, refused or aborted. |

`CooldownRespected` allows one thing on purpose: a cooldown is a fixed window, not a sliding one. With `rate` 2, one use at
the end of a window and two in the next can be close together. So up to `2 * rate - 1` uses may lie within `per`. With
`rate` 1 it is exactly one.

## Bugs

All are in the current code, and each has a script in `repro/` that shows it with the real library.

| Name | What happens | Where | Trigger | Property | Config |
| --- | --- | --- | --- | --- | --- |
| `DeletedWhileWoken` | The limit stops working. `release` deletes the mapping entry when the queue looks empty, but the last waiter was just taken off the queue and is about to run. The next invocation gets a new semaphore and runs beside it. | `cooldowns.py:284` | `wait=True`; the last waiter gets its turn; another invocation arrives at any time while it runs. | `LimitRespected` | `DeletedWhileWoken.cfg` |
| `ExtraRelease` | A slash invocation that fails before its callback releases a slot that it does not hold. A refused user frees the slot of the running one, so the next user gets in. | `hybrid.py:531` | Hybrid command used as a slash command; the limit is reached, or a check, converter, cooldown or `before_invoke` fails while another invocation runs. | `LimitRespected` | `ExtraRelease.cfg` |
| `KeyRecomputed` | The key is computed again at release. If it changed, the old key's slot is never given back: with `number=1` the command is refused, or waits, forever for that key. Or it frees another invocation's slot, and too many run. | `cooldowns.py:274` | `BucketType.role` and the member's top role changes, or `BucketType.category` and the channel moves, or a thread's parent channel leaves the cache (then the key raises). It must happen while the command runs. | `RefusedOnlyWhenFull`, `LimitRespected`, `EveryInvocationEnds` | `KeyRecomputed.cfg`, `KeyRecomputedLimit.cfg`, `KeyRecomputedHangs.cfg` |
| `Overtaking` | A woken waiter has to compete for its slot. If a newcomer takes it first, the waiter goes to the end of the queue. This can repeat without end. | `cooldowns.py:216` | `wait=True`; a message arrives in the event loop iteration in which a slot is released. | `NoOvertaking`, `EveryInvocationEnds` | `Overtaking.cfg`, `OvertakingStarves.cfg` |
| `CancelledWaiterLeaks` | An entry nobody uses stays in the mapping until the key is used again. | `cooldowns.py:267` | `wait=True`; a waiter is cancelled after it was woken and before it runs, and all others in the queue are cancelled too. | `NoIdleEntry` | `CancelledWaiterLeaks.cfg` |
| `LastGoesBack` | A running cooldown is forgotten. Handling an older message sets the bucket's `_last` back, so the cache cleanup thinks that the bucket is expired. | `app_commands/checks.py:162` | An older message of the same key is handled after a newer one, for example after a slow check, or after waiting in another channel's queue. | `CooldownRespected` | `LastGoesBack.cfg` |
| `FactoryRace` | Simultaneous uses each get a cooldown of their own, so all are accepted. | `app_commands/checks.py:392` | `app_commands.checks.dynamic_cooldown` with a coroutine that really waits. | `CooldownRespected` | `FactoryRace.cfg` |

### Smallest fixes, as modeled

- `DeletedWhileWoken`: keep the entry while anybody is inside `_Semaphore.acquire`, woken waiters included. The
  `Overtaking` fix does this as well, so it is enough to do that one.
- `Overtaking`: `release` hands the slot to the first pending waiter and leaves `value` alone. `value` grows only if nobody
  waits. A waiter that is cancelled after it got the slot calls `release`.
- `CancelledWaiterLeaks`: when `_Semaphore.acquire` raises, `MaxConcurrency.acquire` deletes the entry if all slots are
  free and the entry is still this semaphore.
- `KeyRecomputed`: compute the key once, in `prepare`, and use it for both releases. `prepare` can leave it on the context.
  `hooked_wrapped_callback` and `_invoke_with_namespace` must read it before the callback starts, because the callback may
  invoke another command with the same context.
- `ExtraRelease`: `_invoke_with_namespace` releases only if `prepare` returned.
- `LastGoesBack`: `self._last = max(self._last, current)`.
- `FactoryRace`: `bucket = mapping.setdefault(k, bucket)`.

With all of them applied to a copy of the library, none of the scripts in `repro/` shows its bug any more.

## Looked like bugs, but aren't

`repro/not_bugs.py` shows the first four.

- **Cancelling a woken waiter** does not lose the wake-up. The `except` block in `_Semaphore.acquire` wakes the next one.
- **Commands copied into cogs.** With `max_concurrency` below `@command`, all instances of a cog class share one limit.
  Above it, each instance has its own. This is inconsistent, but the limit holds for each registered command.
- **Text and slash use of a hybrid command** in a cog, also in groups, share one limit. The copies are linked correctly.
- **A message sent during a cooldown is refused, even if the cooldown is over when its turn comes** (`wait=True`). Cooldowns
  are measured with message times on purpose. The reported `retry_after` counts from the time the message was sent.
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
`Overtaking`, because handing the slot over fixes both.

State counts of failing configs vary a little between runs, because TLC stops at the first violation that a worker finds.
Times are TLC's own, with 2 workers on a busy PC.

| Config | Bounds | Expected result | Distinct states | Time |
| --- | --- | --- | --- | --- |
| `CommandConcurrency.cfg` | 3 tasks, 2 keys, `number` 1 and 2, both `wait` values | no error | 78,430 | 48 s |
| `FourTasks.cfg` | 4 tasks, 1 key, `number` 1 and 2, both `wait` values | no error | 183,356 | 2 min 50 s |
| `AsWritten.cfg` | 3 tasks, 2 keys, nothing fixed | fails (first found: `SlotsAccounted`) | 134 | 3 s |
| `DeletedWhileWoken.cfg` | 3 tasks, 2 keys | fails `LimitRespected` | 7,185 | 3 s |
| `ExtraRelease.cfg` | 3 tasks, 2 keys | fails `LimitRespected` | 4,051 | 3 s |
| `KeyRecomputed.cfg` | 3 tasks, 2 keys | fails `RefusedOnlyWhenFull` | 201 | 10 s |
| `KeyRecomputedLimit.cfg` | 3 tasks, 2 keys | fails `LimitRespected` | 7,516 | 4 s |
| `KeyRecomputedHangs.cfg` | 2 tasks, 2 keys, `wait=True` | fails `EveryInvocationEnds` | 10,773 | 8 s |
| `Overtaking.cfg` | 3 tasks, 2 keys | fails `NoOvertaking` | 7,308 | 7 s |
| `OvertakingStarves.cfg` | 3 tasks, 1 key, `wait=True` | fails `EveryInvocationEnds` | 723 | 6 s |
| `CancelledWaiterLeaks.cfg` | 3 tasks, 2 keys | fails `NoIdleEntry` | 2,100 | 2 s |
| `CommandCooldown.cfg` | 3 messages, 2 keys, `rate` 1 and 2, both APIs | no error | 302,618 | 2 min 35 s |
| `CooldownFourMessages.cfg` | 4 messages, 1 key, `rate` 2, both APIs | no error | 105,400 | 56 s |
| `CooldownFiveMessages.cfg` | 5 messages, 1 key, `rate` 2, `ext.commands` only, safety only | no error | 205,774 | 14 s |
| `CooldownAsWritten.cfg` | 3 messages, 2 keys, nothing fixed | fails (first found: `CooldownRespected`) | 42,645 | 12 s |
| `LastGoesBack.cfg` | 3 messages, 2 keys | fails `CooldownRespected` | 55,069 | 5 s |
| `FactoryRace.cfg` | 3 messages, 2 keys | fails `CooldownRespected` | 41,040 | 4 s |

### Commands

Run them in this folder. They need Java, `tla2tools.jar` and Python.

```
java -XX:+UseParallelGC -cp tla2tools.jar tlc2.TLC -lncheck final -coverage 1 -config CommandConcurrency.cfg CommandConcurrency.tla
java -XX:+UseParallelGC -cp tla2tools.jar tlc2.TLC -lncheck final -coverage 1 -config CommandCooldown.cfg CommandCooldown.tla

python run_all.py "java -XX:+UseParallelGC -cp tla2tools.jar tlc2.TLC"      # all configs, one after another
python mutations.py "java -XX:+UseParallelGC -cp tla2tools.jar tlc2.TLC"    # can the properties fail?
python repro/run_all.py                                                     # with the library installed; no network
```

### Is the model empty or too small?

- `-coverage 1` shows that every action is taken, in both models.
- `mutations.py` breaks a model in one place and checks that the right property notices. It covers the properties that no bug
  config fails: `SlotsAccounted`, `NoLostWakeup` and `RefusedForAReason`. `EveryMessageDecided` is a plain sanity check. It
  is not covered by a mutation.
- Three tasks are one that holds a slot, one that waits and one that arrives. Every bug found needs at most three. With
  `number` 2, two holders and two waiters need four tasks. `FourTasks.cfg` has them and finds nothing new. Tasks repeat
  without end, so runs are not bounded in length.
- Two keys are enough for "release under another key". Different keys share only the mapping, not a semaphore.
- With `rate` 2, `LastGoesBack` needs five messages: two uses, a late older message, and two more uses. With four messages
  the property cannot notice it. `CooldownFiveMessages.cfg` is there for this.
- The clock runs for 4 or 5 ticks and `per` is 2 ticks. That fits two full windows.

## Assumptions that TLC does not check

- User code ends in the end: checks, converters, hooks, callbacks and error handlers. Without this, a callback that never
  returns keeps its slot forever, and that is the user's bug. Arrivals, failures, cancellations and key changes are never
  assumed to happen.
- An invocation that can continue does continue (weak fairness for each task). asyncio gives this.
- Everything runs on one event loop thread. An action is the code between two awaits that really suspend.
  `MaxConcurrency.release` is a coroutine, but never suspends.
- The model allows any number of steps between waking a waiter and running it. In asyncio it is at most about one loop
  iteration. So the model has more orders than reality. That is why each bug was also reproduced in the library.
- The clock never goes back, and the clocks of Discord and of the PC agree. If they differ by more than `per`,
  `is_on_cooldown` can drop a running cooldown, because it cleans up with the local clock.

## Left out

- `after_invoke` hooks and error handlers do nothing in the model except take time.
- Cooldown keys that change: each use computes its key once, so nothing has to match later.
- Changing `max_concurrency` while the command runs (`Command.update`, or replacing the private attribute).
- A callback that invokes its own command with `Command.invoke` while it holds the slot. With `wait=True` and `number=1` it
  waits for itself, like any lock that is not reentrant.
- Buckets that no later use cleans up. The cache is cleaned only when the command is used, so entries stay until then.
