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
`Fixed` in a config is the set of bugs that are treated as fixed. With `Fixed = {}` a model describes the library at commit
`6a4a72e4`, which has them all. "As written" in the models and in config names means that commit.
`Wrong` is a set of mistakes in a fix. Three configs use it to show that the properties notice them.

## What is modeled

An invocation of a command goes through these steps. Each can be interleaved with other invocations, and can fail or be
cancelled.

1. Checks run (`Command.can_run`).
2. `Command.prepare` acquires a slot from `MaxConcurrency`. It maps the key to a `_Semaphore` with a counter and a queue
   of futures. The entry is created on first use and deleted when nobody uses it. Waiting has two parts: the future is
   pending, and later it has a result (or is cancelled) but the coroutine has not run yet.
3. With the slot held: cooldown, converters and `before_invoke` hooks. If one fails, `prepare` releases the slot.
4. If a subclass overrides `prepare`, the rest of its code runs. It can fail, or invoke another command.
5. The callback runs. Then the slot is released, then the `after_invoke` hooks run.

`Command.update` can run at any time.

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
| `NoDeadFutures` | The queue has only futures of tasks that are still inside `acquire`. |
| `EveryInvocationEnds` | Liveness: every invocation ends, so nobody waits forever. |
| `WokenWaiterRuns` | A waiter whose turn has come runs or is cancelled. It never goes back to the end of the queue. This is not promised by the docs. It is a property of the fix for `WaiterStarves`, so only configs with that fix check it. |
| `CooldownRespected` | While a cooldown window runs, at most `rate` uses are accepted. |
| `RefusedForAReason` | A message is refused only if it was sent before the end of a window of the same command and key. |
| `EveryMessageDecided` | Liveness: every message is accepted, refused or aborted. |

A window begins with its first use and ends exactly `per` seconds later. A message sent at that moment begins the next one.
So messages at 0, 60, 60, 60 and 61 seconds, with one use per 60 seconds, give uses at 0 and 60.

A cooldown is a fixed window, not a sliding one. With `rate` 2, one use at the end of a window and two in the next can be
close together. That is not counted as a bug.

## Bugs

Commit `6a4a72e4` has these bugs. Places and line numbers are those of that commit.

| Name | What happens | Where (in `discord/`) | Trigger | Property | Config |
| --- | --- | --- | --- | --- | --- |
| `DeletedWhileWoken` | The limit stops working. `release` deletes the mapping entry when the queue looks empty, but the last waiter was just taken off the queue and is about to run. The next invocation gets a new semaphore and runs beside it. | `ext/commands/cooldowns.py:284` | `wait=True`; the last waiter gets its turn; another invocation arrives at any time while it runs. | `LimitRespected` | `DeletedWhileWoken.cfg` |
| `ExtraRelease` | A slash invocation that fails before its callback releases a slot that it does not hold. A refused user frees the slot of the running one, so the next user gets in. | `ext/commands/hybrid.py:531` | A hybrid command used as a slash command. The limit is reached, or a check, converter, cooldown or `before_invoke` fails while another invocation runs. | `LimitRespected` | `ExtraRelease.cfg` |
| `KeyRecomputed` | The key is computed again at release. If it changed, the old key's slot is never given back: with `number=1` the command is refused, or waits, forever for that key. Or it frees another invocation's slot, and too many run. | `ext/commands/cooldowns.py:274` | While the command runs: with `BucketType.role` the member's top role changes, or with `BucketType.category` the channel moves or a thread's parent channel leaves the cache (then the key raises). | `RefusedOnlyWhenFull`, `LimitRespected`, `EveryInvocationEnds` | `KeyRecomputed.cfg`, `KeyRecomputedLimit.cfg`, `KeyRecomputedHangs.cfg` |
| `OverrideLeaks` | The slot is never given back. A subclass overrides `prepare`, calls `super().prepare(ctx)`, and what it does after that fails or is cancelled. Only the wrapper of the callback releases, and it never starts. With `number=1` the command is refused, or waits, forever. | `ext/commands/core.py:1056`, `core.py:1629` | A text invocation of such a command. Slash invocations release in a `finally`. | `RefusedOnlyWhenFull` | `OverrideLeaks.cfg` |
| `UpdateDropsLimiter` | `Command.update(help=...)`, or any other argument, removes the limit and the cooldown. If it happens while the command runs, that slot is never released, and those who wait for it wait forever. | `ext/commands/core.py:602` | `max_concurrency` or `cooldown` above `@command`. | `LimitRespected`, `EveryInvocationEnds`, `CooldownRespected` | `UpdateDropsLimiter.cfg`, `UpdateHangs.cfg`, `UpdateDropsCooldown.cfg` |
| `SharedLimiter` | Instances of one cog limit each other, for example in two bots in one process. One bot refuses a command although nothing runs there. Copies of a copied command share a limiter again, too. | `ext/commands/core.py:633`, `core.py:635`, `ext/commands/cooldowns.py:101`, `app_commands/checks.py:374` | Two instances of a cog class. `max_concurrency` or a per-key cooldown below `@command`, or a global cooldown or an `app_commands.checks` cooldown in any place. | `RefusedOnlyWhenFull`, `RefusedForAReason` | `SharedLimiter.cfg`, `SharedCooldown.cfg` |
| `WaiterStarves` | A waiter can wait forever while others keep running. A woken waiter competes for its slot. If a newcomer takes it first, the waiter goes to the end of the queue, and this can repeat without end. | `ext/commands/cooldowns.py:216` | `wait=True`; messages keep arriving in the event loop iteration in which a slot is released. | `EveryInvocationEnds` | `WaiterStarves.cfg` |
| `LastGoesBack` | A running cooldown is forgotten. Handling an older message sets the bucket's `_last` back, so the cache cleanup thinks that the bucket is expired. | `app_commands/checks.py:162` | An older message of the same key is handled after a newer one, for example after a slow check, or after waiting in another channel's queue. | `CooldownRespected` | `LastGoesBack.cfg` |
| `QueryClock` | Asking about a cooldown ends it, also for other keys. `is_on_cooldown`, `get_cooldown_retry_after` and `reset_cooldown` clean up the cache with the local clock, but buckets have Discord's time. | `ext/commands/core.py:1001`, `1021`, `1046` | The local clock is ahead. The last part of the cooldown, as long as the difference, is lost. | `CooldownRespected` | `QueryClock.cfg` |
| `ExpiryBoundary` | At exactly `per` seconds after the window began, `ext.commands` accepts every message, and `app_commands` refuses every one with "Try again in 0.00s". The window is compared with `>`. So `update_rate_limit` returns 0.0, and `if retry_after:` takes that for "accepted". | `app_commands/checks.py:119`, `checks.py:384`, `ext/commands/cooldowns.py:124`, `ext/commands/core.py:954` | Equal times, to the millisecond. | `CooldownRespected`, `RefusedForAReason` | `ExpiryBoundary.cfg`, `ExpiryRefuses.cfg` |
| `FactoryRace` | Simultaneous uses each get a cooldown of their own, so all are accepted. | `app_commands/checks.py:392` | `app_commands.checks.dynamic_cooldown` with a coroutine that really waits. | `CooldownRespected` | `FactoryRace.cfg` |
| `StaleBucket` | A use gets the length of an old, expired cooldown instead of its own. If the old one was shorter, the next use is accepted too early. | `app_commands/checks.py:389` | `app_commands.checks.dynamic_cooldown` with a `key` coroutine that really waits, and lengths that differ. | `CooldownRespected` | `StaleBucket.cfg` |
| `CancelledWaiterLeaks` | Cancelled waiters leave things behind: an entry that nobody uses stays in the mapping until the key is used again, and their futures stay in the queue until the next release. | `ext/commands/cooldowns.py:267`, `cooldowns.py:222` | `wait=True`. For the entry: a waiter is cancelled after it was woken and before it runs, and all others in the queue are cancelled too. For the futures: any waiter is cancelled. | `NoIdleEntry`, `NoDeadFutures` | `CancelledWaiterLeaks.cfg`, `CancelledFuturesStay.cfg` |

### Is `SharedLimiter` deliberate?

Nothing says so, and the history points the other way.

- Until 2021 each copy of a command made its own `CooldownMapping`, also with the decorator below `@command`. Commit
  `f2d5ab6f` ("Provide a dynamic cooldown system") put the mapping on the function instead. Since then the copies share
  it. The commit does not mention this.
- `bf84c633` added `max_concurrency` together with code that copies it for each copy of the command. The code does nothing
  if the decorator is below `@command`, because both copies then have the same object.
- `9827d6ee` is called "Fix issue with decorator order with checks and cooldowns". So the order was not meant to matter.
- The docs call `BucketType.default` "global", but do not say what happens with several bots. No test covered it.

### Fixes

This is what each name in `Fixed` stands for.

- `DeletedWhileWoken`: keep the entry while anybody is inside `_Semaphore.acquire`, woken waiters included. The
  `WaiterStarves` fix does this as well, so it is enough to do that one.
- `WaiterStarves`: `release` hands the slot to the first pending waiter and leaves `value` alone. `value` grows only if
  nobody waits. A waiter that is cancelled after it got the slot calls `release`.
- `CancelledWaiterLeaks`: a waiter that is cancelled before it got a slot removes its future from the queue, and gives
  back nothing. When `_Semaphore.acquire` raises, `MaxConcurrency` deletes the entry if all slots are free and the entry
  is still this semaphore.
- `KeyRecomputed`: the record of an acquired slot, see below, has its key and its semaphore, and `release` uses them. It
  computes the key only for a message without a slot, to find one that was acquired by hand.
- `ExtraRelease` and `OverrideLeaks` have one fix: each acquired slot has one record (`_Slot`), and each invocation owns
  at most one of them. `MaxConcurrency.acquire` makes the record, and `release` takes it away.
  `Command.invoke`, `Group.invoke` and `_invoke_with_namespace` run as an `_Invocation`. A context variable says which
  one runs, not the `Context`: a hook, callback or override of `prepare` can invoke other commands with the same
  `Context`. The first slot of the command's own limiter that is acquired for the invocation is its own, no matter if
  `Command.prepare` or an override acquired it, and in which task. Slots that a check acquires are not. When the
  invocation ends, it gives its slot back if nobody did before. If the slot only comes after that, because a task that
  an override started was still waiting or was still busy with the checks, it is given back at once. After the end the
  invocation keeps no `Context`.
  A call of `Command.prepare` that is not the one of the running invocation, for example in a hook, a check or for
  another `Context`, gives the slot to its caller, who has to release it.
  A subclass can give the base class something else than the message, for example the author, or count by itself. When
  `Command.prepare` has called its `acquire`, the invocation then only knows that it has a slot. At the end it calls
  `release`, which looks for the slot like for one that was acquired by hand. The `Context` finds such a slot, too, for
  example if code calls `prepare` and `release` itself.
  At the end, `release` gets the message that the `Context` had when `Command.prepare` called `acquire`, since code can
  replace `ctx.message`. If `prepare` fails, `release` gets the `Context`.
  The slot of an invocation belongs to its `Context`. Only this `Context`, its message or the end of the invocation
  releases it. A slot that was acquired by hand belongs to the message. `release` first looks for a slot of the same
  object, then for one of an equal message with the same key, for example one that was fetched again. Another message with
  the same key can release a slot that was acquired by hand too, but not with the `Context` of a command that has this
  limiter. So `release(ctx)` frees nothing for a use that was refused, failed a check, was cancelled or has given its slot
  back, also if its key can no longer be computed, for example because the channel was deleted.
  If a message has several slots, those of the running invocation go first, and of these the ones that were acquired by
  hand. The latest goes first.
  Python can collect a task that waits for something nobody refers to. Its cleanup then runs while another invocation is
  the current one, and leaves the context variable alone.
- `UpdateDropsLimiter`: `update` keeps the limiter and the cooldown, unless it gets a new one as an argument. A hybrid
  command also keeps the checks of its app command, for example `app_commands.checks.cooldown` above
  `@bot.hybrid_command`, and a hybrid group those of its fallback.
  After a replacement, whoever holds a slot of the old limiter, or waits for one, gives it back
  there. This also holds for an override of `prepare` that calls `acquire` itself. The `SharedLimiter` fix needs
  `update` to keep them as well: otherwise it would bring back the limiter below `@command`, which all instances share.
- `SharedLimiter`: copying a command always copies its limiter and its cooldown, with their class. The copies share no
  `Cooldown`. The copies are shallow, so attributes of subclasses are kept, and only the state is new. Commands that were
  given one limiter object as an argument, or with `command_attrs`, share one copy of it in each cog instance, and in a
  copy of the group that they belong to. A copy has no limit that `update` removed. A cooldown above `@command` beats the
  one of `command_attrs`, like one below it and like `max_concurrency` do. For `app_commands.checks`, each cog
  instance has a dictionary with the state of each decorator. Commands get it when they are copied into the cog. So one
  decorator object on several commands is one cooldown, within a cog instance or outside of cogs, and a removed cog can be
  freed. Text and slash use of a hybrid command go through one command object, so they still share.
- `LastGoesBack`: a bucket is not used any more when its window is over, no matter when it was used last. It is thrown
  away later, when `per` seconds have also passed since its last use, because an older message can still come.
  `Cooldown.reset` also
  forgets the window. So a refused use does not keep an expired bucket either: before, a dynamic cooldown could go on
  with its old length for up to `per` seconds after a refused use.
- `QueryClock`: pass the message's time to `get_bucket` in all three methods. `is_on_cooldown` and
  `get_cooldown_retry_after` give it a copy of the cache, so that asking deletes and replaces no bucket.
- `ExpiryBoundary`: `>=` instead of `>` in all three comparisons, and `if retry_after is not None:`.
- `StaleBucket` and `FactoryRace`: after `key` and again after the factory, use an entry only if it exists and is not
  expired. If the factory returned `None`, there is no cooldown, whatever the cache has.

Four simpler fixes are wrong:

- A cancelled waiter that releases if `future.cancel()` returns `False`. It also returns `False` if cancelling the task
  has already cancelled the future. Then a waiter gives away a slot it never had, and too many run.
  `PendingCancelReleases.cfg` shows it.
- One record in the `Context`. A nested invocation takes it, and the outer slot is never given back. `SharedRecord.cfg`
  shows it.
- Taking the slot of a check for the invocation's own. A check that calls `prepare` of the same command, for example for
  another user, gets a slot. If the invocation owns that one, the outer slot is never given back.
  `ClaimAfterChecks.cfg` shows it.
- `mapping.setdefault` after the factory. It can keep an entry that expired while the factory was awaited. `mutations.py`
  shows it.

## The library with the fixes

`tests/test_ext_commands_limits.py` tests each fix with a real `Bot` and fake events.
`tests/test_ext_commands_end_to_end.py` logs a `Bot` in to a fake Discord on 127.0.0.1. Run them from the root of the
repository with `python -m pytest tests`.

The tests also cover what the models leave out: nested invocations, `Command.update` with a new limiter, and limiters that
commands share on purpose.

### Behavior that differs from `6a4a72e4`

- Waiting commands run in the order they came. A new one does not get a free slot before them.
- A command can not free the slot of somebody else's running use by releasing with its own message. It can still free one
  that was acquired by hand.
- `Command.update` does not reset or remove a limiter that is not among its arguments.
- Cog instances do not share limits and cooldowns. Two bots in one process each have their own. If a cog is removed and a
  new instance of the same class is added, its cooldowns start from zero.
- A message sent exactly at the end of a cooldown is accepted, once per `rate`.

### Known limits

- In a command that is limited itself, `release(ctx)` gives back the slot of that command, or does nothing if it is given
  back already. To free a slot of the same limiter that another message acquired, call it with that message.
- An override of `prepare` that acquires a slot itself and also calls `super().prepare` in a task that outlives the
  invocation has to release the second slot itself.
- Code that calls `Command.prepare` directly has to release the slot itself. An override of `Command.invoke` that calls
  `prepare` and then `hooked_wrapped_callback` without an invocation gets the slot released when the callback ends. If it
  fails between the two, the slot is lost. If `Command.update` replaces the limiter between the two, the slot of
  the old one is lost. Such an override also releases the latest slot of its message, so two invocations that run at
  once with one `Context` can mix up theirs if their keys differ.
- Copies of a subclass of `MaxConcurrency` or `CooldownMapping` are shallow, so they share a dictionary or list that the
  subclass keeps in an attribute of its own. If that counts uses, for example a semaphore, the copies limit each other.
  Such a class has to override `copy`.
- A message that was sent long before the current window, and is handled after the message that began the window, is
  refused too, with a `retry_after` that is longer than `per`. For example, one that was sent 20 seconds before a window
  of 10 seconds began gets 30 seconds.
- A subclass of `Cooldown` that replaces `update_rate_limit` has to set `_window`, which decides when a bucket expires.
- `app_commands` groups that are not in a cog share a cooldown between their instances: the decorator does not belong to
  any cog.
- An override of `prepare` that calls `super().prepare` with another `Context`, or in a task with an empty
  `contextvars.Context`, has to release the slot itself. The invocation only gives back what was acquired for its own
  `Context`, and finds it with a context variable.
- An override of `prepare` that calls `acquire` itself, on a subclass of `MaxConcurrency` whose `acquire` does not call
  the one of the base class or gives it another message, has to release the slot itself. The library does not learn of
  that slot. With the library's own `prepare`, such subclasses get their slots back.
- If a subclass gives the base class something that is not equal to the message, and code releases the slot of an
  invocation by hand, the end of the invocation calls `release` again. If the subclass gives the same object, or equal
  ones, for several invocations, that can free the slot of another one, as on `6a4a72e4`. If the subclass also protects
  the `acquire` of the base class from being cancelled, and the invocation is cancelled while it waits, the slot that
  comes later stays taken.
- If a subclass acquires a slot for somebody else while `Command.prepare` calls its `acquire`, `release` with the
  `Context` can free that slot, if both have the same key and the use has no slot itself, as on `6a4a72e4`.
- If the key has changed, a slot that was acquired by hand is only found with the object that it was acquired with. A
  subclass that gives the base class a new object each time can lose it then, as on `6a4a72e4`. The same holds for the
  slot of an invocation, unless the new object is a copy of the message.
- An override of `prepare` can go on in a task of its own after the invocation has ended, and only then call `acquire`
  or `super().prepare`. Such a slot stays taken until the override releases it.
- `release` with the bare message of a use without a slot can free a slot that somebody acquired by hand under the same
  key. With the `Context` it can not, if the command has this limiter.
- If `acquire` is called by hand and refuses, a `release` after it can also free a slot that somebody else acquired by
  hand, as on `6a4a72e4`. It looks the same as a command that unlocks what another one has locked.
- If a command invokes another one with a new `Context` of the same message, `release` with the bare message also finds
  the slot of the outer one. With the new `Context` it only finds one that the outer one acquired by hand besides its own.
- If code releases the slot of an invocation and acquires another one for the same `Context`, the end of the invocation
  gives back that one.
- A subclass of `MaxConcurrency` that replaces `acquire` without calling the one of the base class has to replace
  `release`, too.
- A use that is handled late can find that its cooldown was thrown away. For example, a user uses a command with a
  cooldown of 60 seconds at 0 and at 59, and a slow check holds up the second use. If somebody else uses the command at 61
  before the check is done, the use of 59 is accepted. This is as on `6a4a72e4`.

## Looked like bugs, but aren't

- **Cancelling a woken waiter** does not lose the wake-up. The `except` block in `_Semaphore.acquire` wakes the next one.
- **Text and slash use of a hybrid command** in a cog, also in groups, share one limit. The copies are linked correctly.
- **A message sent during a cooldown is refused, even if the cooldown is over when its turn comes** (`wait=True`).
  Cooldowns are measured with message times on purpose. The reported `retry_after` counts from the time the message was
  sent.
- **Waiters that do not run in the order they came.** The docs only say that the command waits "for the queue to be over".
  The bug is that a waiter can wait forever.
- **A group and its subcommand** never hold slots at the same time. `Group.invoke` releases the group's slot before it
  invokes the subcommand. So each is a separate invocation in the model.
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
| `CommandConcurrency.cfg` | 3 tasks, 1 instance, 2 keys, `number` 1 and 2, both `wait` values | no error | 47,542 | 30 s |
| `FourTasks.cfg` | 4 tasks, 1 instance, 1 key, otherwise the same | no error | 114,748 | 1 min 29 s |
| `TwoInstances.cfg` | 3 tasks, 2 instances, 1 key, otherwise the same | no error | 47,542 | 28 s |
| `CommandCooldown.cfg` | 3 messages, 2 instances, 1 key, `rate` 1 and 2, clocks equal or 3 ticks apart, both APIs | no error | 396,816 | 3 min 14 s |
| `CooldownRateTwo.cfg` | 4 messages, 1 instance, `rate` 2, otherwise the same, safety only | no error | 128,330 | 12 s |
| `CooldownDynamic.cfg` | 3 messages, 1 instance, `rate` 1, the factory returns `None`, 1 or 3 ticks, safety only | no error | 440,486 | 24 s |
| `AsWritten.cfg` | 3 tasks, 1 instance, 2 keys, nothing fixed | fails (first found: `SlotsAccounted`) | 164 | 2 s |
| `DeletedWhileWoken.cfg` | 3 tasks, 2 keys | fails `LimitRespected` | 7,052 | 3 s |
| `ExtraRelease.cfg` | 3 tasks, 2 keys | fails `LimitRespected` | 4,034 | 3 s |
| `KeyRecomputed.cfg` | 3 tasks, 2 keys | fails `RefusedOnlyWhenFull` | 212 | 2 s |
| `KeyRecomputedLimit.cfg` | 3 tasks, 2 keys | fails `LimitRespected` | 7,626 | 3 s |
| `KeyRecomputedHangs.cfg` | 2 tasks, 2 keys, `wait=True` | fails `EveryInvocationEnds` | 4,209 | 4 s |
| `OverrideLeaks.cfg` | 3 tasks, 2 keys | fails `RefusedOnlyWhenFull` | 518 | 2 s |
| `UpdateDropsLimiter.cfg` | 3 tasks, 2 keys | fails `LimitRespected` | 1,611 | 2 s |
| `UpdateHangs.cfg` | 2 tasks, 2 keys, `wait=True` | fails `EveryInvocationEnds` | 1,768 | 3 s |
| `WaiterStarves.cfg` | 3 tasks, 1 key, `wait=True` | fails `EveryInvocationEnds` | 471 | 3 s |
| `CancelledWaiterLeaks.cfg` | 3 tasks, 2 keys | fails `NoIdleEntry` | 2,233 | 2 s |
| `CancelledFuturesStay.cfg` | 3 tasks, 2 keys | fails `NoDeadFutures` | 2,231 | 2 s |
| `SharedLimiter.cfg` | 3 tasks, 2 instances, 1 key | fails `RefusedOnlyWhenFull` | 56 | 2 s |
| `PendingCancelReleases.cfg` | 3 tasks, 2 keys, everything fixed, but one fix is wrong | fails `LimitRespected` | 7,018 | 3 s |
| `SharedRecord.cfg` | the same, another fix is wrong | fails `SlotsAccounted` | 1,012 | 2 s |
| `ClaimAfterChecks.cfg` | the same, another fix is wrong | fails `SlotsAccounted` | 2,254 | 5 s |
| `CooldownAsWritten.cfg` | 3 messages, 2 instances, nothing fixed | fails (first found: `RefusedForAReason`) | 857 | 2 s |
| `LastGoesBack.cfg` | 3 messages, 2 instances | fails `CooldownRespected` | 19,235 | 3 s |
| `FactoryRace.cfg` | 3 messages, 2 instances | fails `CooldownRespected` | 27,879 | 3 s |
| `StaleBucket.cfg` | 3 messages, 1 instance, the factory returns `None`, 1 or 3 ticks | fails `CooldownRespected` | 168,527 | 9 s |
| `ExpiryBoundary.cfg` | 3 messages, 2 instances | fails `CooldownRespected` | 18,088 | 3 s |
| `ExpiryRefuses.cfg` | 3 messages, 2 instances, `app_commands` only | fails `RefusedForAReason` | 28,710 | 3 s |
| `UpdateDropsCooldown.cfg` | 3 messages, 2 instances | fails `CooldownRespected` | 2,328 | 2 s |
| `QueryClock.cfg` | 3 messages, 2 instances, local clock 3 ticks ahead | fails `CooldownRespected` | 1,683 | 2 s |
| `SharedCooldown.cfg` | 3 messages, 2 instances | fails `RefusedForAReason` | 488 | 2 s |

### Commands

Run them in this folder. They need Java, `tla2tools.jar` and Python.

```
java -XX:+UseParallelGC -cp tla2tools.jar tlc2.TLC -lncheck final -coverage 1 -config CommandConcurrency.cfg CommandConcurrency.tla
java -XX:+UseParallelGC -cp tla2tools.jar tlc2.TLC -lncheck final -coverage 1 -config CommandCooldown.cfg CommandCooldown.tla

python run_all.py "java -XX:+UseParallelGC -cp tla2tools.jar tlc2.TLC"      # all configs, one after another
python mutations.py "java -XX:+UseParallelGC -cp tla2tools.jar tlc2.TLC"    # can the properties fail?
```

### Is the model empty or too small?

- `-coverage 1` shows that every action is taken, in both models, except two. `Update` does nothing once
  `UpdateDropsLimiter` is fixed, and `NestedInvoke` only does something if it can take the slot of the outer
  invocation. So they are only enabled in the configs that show those mistakes.
- `mutations.py` breaks a model in one place and checks that the right property notices. It covers `SlotsAccounted`,
  `NoLostWakeup`, `NoDeadFutures`, `EveryInvocationEnds`, `CooldownRespected` with `rate` 2, `RefusedForAReason`, and the
  plain `setdefault`. `EveryMessageDecided` and `WokenWaiterRuns` are not covered.
- Three tasks are one that holds a slot, one that waits and one that arrives. Every bug found needs at most three. With
  `number` 2, two holders and two waiters need four tasks. `FourTasks.cfg` has them and finds nothing new. Tasks repeat
  without end, so runs are not bounded in length.
- Two keys are enough for "release under another key", and two instances for "limited by another instance". Once the
  limiters are separate, an instance is like a further key. That is why `TwoInstances.cfg` has as many states as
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
  iteration. So the model has more orders than reality. That is why each bug was also reproduced with the real library.
- Discord's clock never goes back.

## Left out

- `after_invoke` hooks and error handlers do nothing in the model except take time.
- Nested invocations as invocations of their own. The model has one per task, and `NestedInvoke` is only what a nested one
  can do to the outer one. If the outer one owns its slot, that slot is also given back too early, by the outer
  one. The model does not have that, and neither a nested one that starts after the callback ended.
- Cooldown keys that change: each use computes its key once, so nothing has to match later.
- A local clock that is behind. The cleanup then only keeps buckets longer.
- One limiter object or decorator object that the user gives to several commands. They share it on purpose. For
  the models, they are one command.
- `Command.update` with a new limiter while the command runs. For a moment, holders of the old and the new limiter run
  together.
- Rounding. With a `per` that a float cannot hold exactly, such as 0.1, a window can end a fraction of a microsecond early
  or late.
- A callback that invokes its own command with `Command.invoke` while it holds the slot. With `wait=True` and `number=1`
  it waits for itself, like any lock that is not reentrant.
- Buckets that no later use cleans up. The cache is cleaned only when the command is used, so entries stay until then.
