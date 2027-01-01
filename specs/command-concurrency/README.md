# Command concurrency and cooldowns

Two TLA+ models of how the library limits the use of a command, and one of a use of a subcommand:

- `CommandConcurrency.tla`: `@commands.max_concurrency(number, per, wait=...)`. At most `number` invocations with the
  same key (the same guild, user, role, ...) run at once. With `wait=False` a further one is refused. With `wait=True` it
  waits.
- `CommandCooldown.tla`: `@commands.cooldown`, `@commands.dynamic_cooldown` and their `app_commands.checks` versions. A
  key has `rate` uses, then has to wait until `per` seconds after the first of them.
- `GroupUse.tla`: one use of `!root sub leaf`, whose commands are unloaded, reloaded or changed while it waits, for
  example for its turn, or whose task is cancelled. See "A use of a subcommand". The rest of this page is about the other two.

The first two are separate because they share no state. The cooldown code only runs while a slot is held, and it can fail there.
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
4. If a subclass overrides `prepare`, the rest of its code runs. It can fail, or invoke another command. It can also give
   the slot back itself, like the callback and an error handler.
5. The callback runs. Then the slot is released, then the `after_invoke` hooks run, also if the callback fails. The error
   handler comes last.

`Command.update` can run at any time.

Slash invocations of hybrid commands (`HybridAppCommand._invoke_with_namespace`) use the same `prepare`, but have their own
error handling and their own release.

A cooldown is measured with the time a message was *sent*, by Discord's clock. Messages can be handled later and in another
order, because checks, converters and `wait=True` take time. The model has the clock, a local clock that may be ahead,
messages with their time, and the cache of buckets. For `dynamic_cooldown`, the function can give each message another
length, or `None` for no cooldown. The model also has `is_on_cooldown`, `get_cooldown_retry_after` and `reset_cooldown`,
which clean up the cache at that commit. In three configs (`Asks`) a message can also ask for help: the help command runs the
checks of each command to see which ones it may list, and a cooldown of `app_commands` is a check. In three others
(`Rebuilds`) the command is hybrid, and gets a new slash half at any time.

Both models have several instances of a cog, for example one in each of two bots. Each has its own copy of the command.

The library with all fixes does the same as the models, step by step, within the bounds of the configs. See
"Does the library do what the models do?".

## Properties

These are about what users see. They look at who runs, waits, is accepted and is refused, and at no semaphore or bucket.

| Property | Meaning |
| --- | --- |
| `LimitRespected` | At most `number` invocations of a command with the same key run at once. One whose user code gave its slot back does not count. |
| `RefusedOnlyWhenFull` | Nobody is refused with `wait=True`, or while fewer than `number` invocations of the command with that key run. |
| `WaitsOnlyWhenFull` | Nobody waits with `wait=False`, or while fewer than `number` invocations of the command with that key run or were just woken. |
| `StagesInOrder` | An invocation goes through its steps in order. A waiter ends only if it is cancelled, and nobody but the user cancels it. |
| `HandlerComesLast` | No error handler runs while its invocation still holds the slot. That the `after_invoke` hooks run before it is in the steps of the model, and the comparison with the library checks it. |
| `EveryInvocationEnds` | Liveness: every invocation ends, so nobody waits forever. |
| `CooldownRespected` | While a cooldown window runs, at most `rate` uses are accepted. |
| `RefusedForAReason` | A message is refused only if `rate` uses were accepted in the window that covers it, and `retry_after` is the time to the end of that window. |
| `FactoryDecides` | The function of `dynamic_cooldown` is asked for the length of each new window, and not while one runs. |
| `HelpListsIt` | Help lists a command to everybody who asks, also during its cooldown. That is how text commands are listed. |
| `QueriesAnswered` | `is_on_cooldown` and `get_cooldown_retry_after` say whether, and how long, a message of any time up to now would be refused. |
| `EveryMessageDecided` | Liveness: every message is accepted, refused or aborted. |

These are about what the library stores. If one fails alone, no user of the command notices, except by the memory in use.

| Property | Meaning |
| --- | --- |
| `SlotsAccounted` | Free slots plus held slots are always `number`, also in a semaphore that is not in the mapping anymore: each slot is given back exactly once. |
| `NoIdleEntry` | The mapping has an entry only while an invocation uses it. |
| `NoDeadFutures` | The queue has only futures of tasks that are still inside `acquire`. |
| `WokenWaiterRuns` | A waiter whose turn has come runs or is cancelled. It never goes back to the end of the queue. This is not promised by the docs. It is a property of the fix for `WaiterStarves`, so only configs with that fix check it. |
| `CacheIsCleaned` | After each use, the cache of the command has no bucket that is over. |

A window begins with its first use and ends exactly `per` seconds later. A message sent at that moment begins the next one.
So messages at 0, 60, 60, 60 and 61 seconds, with one use per 60 seconds, give uses at 0 and 60.

A cooldown is a fixed window, not a sliding one. With `rate` 2, one use at the end of a window and two in the next can be
close together. That is not counted as a bug.

`CommandCooldown` decides this without the library's buckets: `open` has the windows that explain all decisions about a
user so far. A decision that no window explains is wrong. There is one exception and one case that is left open:

- `SentBefore`, the exception: a message that was sent before the running window began, but is handled later, counts in
  this window, however old it is. So it can be refused although no window ran when it was sent, and `retry_after` is then
  longer than `per`. For example, with one use per 10 seconds, messages sent at 100 and 80 and handled in this order give
  a use at 100 and a refusal with 30 seconds. Without the exception, `RefusedForAReason` fails.
- A message from a window that is over by the clock can be handled after its end. Then the window still counts, or is
  forgotten already. That is why `open` can have more than one window. `DelayedUse.cfg` does not leave this open: there the
  window counts for every message that was sent in it. The library does not do that, see "Known limits".

## Bugs

Commit `6a4a72e4` has these bugs. Places and line numbers are those of that commit. Only `RebuiltHalf` came later, with the fix
of `SharedLimiter`, and its lines are those of commit `42bdac57`.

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
| `KeptAlive` | A refused use keeps an expired cooldown alive, because the end of a bucket is measured from its last use. The next use then gets the old length, and the factory is not asked. If the old one was shorter, the use after that is accepted too early. If it was longer, it is refused too late. | `ext/commands/cooldowns.py:124`, `app_commands/checks.py:384` | A cooldown factory with lengths that differ, and a use shortly before the end of the window. | `CooldownRespected`, `RefusedForAReason`, `FactoryDecides` | `KeptAlive.cfg` |
| `OwnRelease` | User code that gives the slot back itself, in an override of `prepare`, the callback or an error handler, gives back that of somebody else, because the library releases again. So does an error handler that releases after a refusal or a failed check, when there is no slot to give back. | `ext/commands/core.py:209`, `ext/commands/hybrid.py:531` | A limit of at least 2, or somebody who gets the slot in between. | `LimitRespected` | `OwnRelease.cfg` |
| `AfterHookSkipped` | If the callback of a slash invocation fails or is cancelled, the `after_invoke` hooks never run, and the error handler runs while the slot is still held. So what the hook cleans up, such as a database connection, stays open. The docs of `Bot.after_invoke` say that it is always called, whether the callback raises or not. | `ext/commands/hybrid.py:534` | A hybrid command used as a slash command. Text invocations run the hooks. | `HandlerComesLast` | `AfterHookSkipped.cfg` |
| `CancelledWaiterLeaks` | Cancelled waiters leave things behind: an entry that nobody uses stays in the mapping until the key is used again, and their futures stay in the queue until the next release. | `ext/commands/cooldowns.py:267`, `cooldowns.py:222` | `wait=True`. For the entry: a waiter is cancelled after it was woken and before it runs, and all others in the queue are cancelled too. For the futures: any waiter is cancelled. | `NoIdleEntry`, `NoDeadFutures` | `CancelledWaiterLeaks.cfg`, `CancelledFuturesStay.cfg` |
| `HelpSpends` | Asking for help uses up the cooldown of every listed command. The user's first real use is refused if the listed command and the one that answers with help are in the same cog, or both in none. While a cooldown runs, a second help fails, whatever cogs they are in. | `app_commands/checks.py:403`, `ext/commands/help.py:682` | A slash command answers with `Context.send_help`, and a hybrid command has an `app_commands.checks` cooldown. | `RefusedForAReason`, `HelpListsIt` | `HelpSpends.cfg`, `HelpFails.cfg` |
| `RebuiltHalf` | A new slash half of a hybrid command forgets the cooldowns of its cog. All new halves of the command, also those in other instances of the cog, share the cache of the decorator instead. | `ext/commands/hybrid.py:688`, `hybrid.py:877`, `app_commands/checks.py:387` | `Command.update(with_app_command=False)` and then `True`, or a new `fallback` for a group, on a command with an `app_commands.checks` cooldown. | `CooldownRespected`, `RefusedForAReason` | `RebuiltForgets.cfg`, `RebuiltShares.cfg` |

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
- `ExtraRelease`, `OverrideLeaks` and `OwnRelease` have one fix: each acquired slot has one record (`_Slot`), and each
  invocation owns at most one of them. `MaxConcurrency.acquire` makes the record, and `release` takes it away.
  `Command.invoke`, `Group.invoke` and `_invoke_with_namespace` run as an `_Invocation`. A context variable says which
  one runs, not the `Context`: a hook, callback or override of `prepare` can invoke other commands with the same
  `Context`. The first slot of the command's own limiter that is acquired for the invocation is its own, no matter if
  `Command.prepare` or an override acquired it, and in which task. Slots that a check acquires are not. When the
  invocation ends, it gives its slot back if nobody did before. If `prepare` fails, also in the code of an override, that
  is before the error handler runs. A slot that comes after the end of the invocation, because a task that an override started was still
  waiting for it or was still busy with the checks, is given back at once. After the end the invocation keeps no
  `Context`.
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
- `AfterHookSkipped`: `_invoke_with_namespace` does what `hooked_wrapped_callback` does for text. When the callback ends,
  in whatever way, it gives the slot back and runs the hooks, and only then the error handler. An error of a hook replaces
  the one of the callback, and the error handler gets it if it is a `CommandError`.
- `UpdateDropsLimiter`: `update` keeps the limiter and the cooldown, unless it gets a new one as an argument. A hybrid
  command also keeps the checks of its app command, for example `app_commands.checks.cooldown` above
  `@bot.hybrid_command`, and a hybrid group those of its fallback.
  After a replacement, whoever holds a slot of the old limiter, or waits for one, gives it back
  there. This also holds for an override of `prepare` that calls `acquire` itself. The `SharedLimiter` fix needs
  `update` to keep them as well: otherwise it would bring back the limiter below `@command`, which all instances share.
  The records of slots know their limiter. So with only the fix for `ExtraRelease` and `OverrideLeaks`, nobody waits
  forever anymore if `update` removes the limiter, but the limit is gone.
- `SharedLimiter`: copying a command always copies its limiter and its cooldown, with their class. The copies share no
  `Cooldown`. The copies are shallow, so attributes of subclasses are kept, and only the state is new. Commands that were
  given one limiter object as an argument, or with `command_attrs`, share one copy of it in each cog instance, and in a
  copy of the group that they belong to. A copy has no limit that `update` removed. A cooldown above `@command` beats the
  one of `command_attrs`, like one below it and like `max_concurrency` do. For `app_commands.checks`, each cog
  instance has a dictionary with the state of each decorator. Commands get it when they are copied into the cog. So one
  decorator object on several commands is one cooldown, within a cog instance or outside of cogs, and a removed cog can be
  freed. Text and slash use of a hybrid command go through one command object, so they still share.
- `LastGoesBack` and `KeptAlive`: a bucket is not used any more when its window is over, no matter when it was used last. It
  is thrown away later, when `per` seconds have also passed since its last use, because an older message can still come.
  `Cooldown.reset` also forgets the window. So a refused use does not keep an expired bucket either: before, a dynamic
  cooldown could go on with its old length for up to `per` seconds after a refused use.
- `QueryClock`: pass the message's time to `get_bucket` in all three methods. `is_on_cooldown` and
  `get_cooldown_retry_after` give it a copy of the cache, so that asking deletes and replaces no bucket.
- `ExpiryBoundary`: `>=` instead of `>` in all three comparisons, and `if retry_after is not None:`.
- `StaleBucket` and `FactoryRace`: after `key` and again after the factory, use an entry only if it exists and is not
  expired. If the factory returned `None`, there is no cooldown, whatever the cache has.
- `HelpSpends`: while `HelpCommand.filter_commands` runs the checks, a context variable tells the cooldown checks to let
  everybody through. So they ask no `key` or factory function either. The variable has the task that help runs in, since
  tasks that a check starts get a copy of it. A check of `app_commands` that refuses the user for another reason leaves the
  command out of the list.
- `RebuiltHalf`: whatever sets the cog of a slash half also sets where its cooldowns are. The cooldowns of a cog that is used
  again go on, since both halves have the same decorator.

Five simpler fixes are wrong:

- A cancelled waiter that releases if `future.cancel()` returns `False`. It also returns `False` if cancelling the task
  has already cancelled the future. Then a waiter gives away a slot it never had, and too many run.
  `PendingCancelReleases.cfg` shows it.
- The keys of all slots in the `Context`, last one first. Two invocations with one `Context` can end in either order, and
  the first one to end then gives back the slot of the other. `KeyStack.cfg` shows it.
- One record in the `Context`. A nested invocation takes it, and the outer slot is never given back. `SharedRecord.cfg`
  shows it.
- Taking the slot of a check for the invocation's own. A check that calls `prepare` of the same command, for example for
  another user, gets a slot. If the invocation owns that one, the outer slot is never given back.
  `ClaimAfterChecks.cfg` shows it.
- `mapping.setdefault` after the factory. It can keep an entry that expired while the factory was awaited. `mutations.py`
  shows it.

## The library with the fixes

Discord's side of all tests comes from the shared fakes in `tests/fakes`, and `tests/limits_application.py` puts them
together. `tests/test_ext_commands_limits.py` tests each fix with a real `Bot`.
`tests/test_ext_commands_limits_model.py` compares the library with the models, and
`tests/test_ext_commands_limits_fuzz.py` uses it at random. `tests/test_ext_commands_end_to_end.py` logs a `Bot` in to a
fake Discord on 127.0.0.1. Run them from the root of the repository with `python -m pytest tests`.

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
- If the callback of a slash invocation fails, its `after_invoke` hooks run, and its error handler runs after them and
  without the slot. So the next use can begin while the error handler still runs, as for text.
- Help that a slash command sends lists a command although its `app_commands.checks` cooldown runs.

### Known limits

- `Command.can_run` of a hybrid command uses up the cooldown of its slash command if code calls it with the `Context` of a
  slash command. Only `HelpCommand.filter_commands` leaves it alone.
- If a check starts tasks while help asks it, cooldowns count in these tasks, as in `6a4a72e4`. This is also true if it waits
  for them, for example with `asyncio.gather(ping.can_run(ctx), ...)`, and for `asyncio.wait_for` before Python 3.12. Such a
  task can go on after help, and use commands.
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
- A message that was sent during a cooldown can be accepted if it is handled after the end of the cooldown, for example
  after a slow check. The cleanup removes the windows of all users when `per` seconds have passed since their last use, by
  the time of the message being handled. A user's own window also ends when a later message of the same user is handled.
  For example, with one use per 60 seconds, one user sends messages at 0 and 59, and the second one waits
  in a check. If anybody else's message at 61 is handled before it goes on, the one from 59 is accepted. With one from
  exactly 60, or with none, it is refused. This is as on `6a4a72e4`. `DelayedUse.cfg` shows it.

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

## Configs

Each bug config leaves out only the fix for that bug, and fixes that hide it. `DeletedWhileWoken.cfg` also leaves out
`WaiterStarves`, because handing the slot over fixes both. `UpdateHangs.cfg` also leaves out `ExtraRelease`, whose fix
remembers the limiter; `UpdateEnds.cfg` is the same with that fix, for text commands. `LastGoesBack.cfg` also leaves out
`KeptAlive`, whose fix does not look at the last use. `DelayedUse.cfg` has every fix, and a stricter promise. The nine
configs with every fix check all properties above, also those about liveness. Only those with `Asks` name `HelpSpends`, since
nobody asks for help in the others, and only those with `Rebuilds` name `RebuiltHalf`.

State counts of failing configs vary a little between runs, because TLC stops at the first violation that a worker finds.
Times are TLC's own, with 4 workers on a busy PC.

| Config | Bounds | Expected result | Distinct states | Time |
| --- | --- | --- | --- | --- |
| `CommandConcurrency.cfg` | 3 tasks, 1 instance, 2 keys, `number` 1 and 2, both `wait` values | no error | 43,068 | 24 s |
| `FourTasks.cfg` | 4 tasks, 1 instance, 1 key, otherwise the same | no error | 113,760 | 1 min 6 s |
| `TwoInstances.cfg` | 3 tasks, 2 instances, 1 key, otherwise the same | no error | 43,068 | 24 s |
| `CommandCooldown.cfg` | 3 messages, 2 instances, 1 key, `rate` 1 and 2, clocks equal or 3 ticks apart, both APIs | no error | 357,352 | 9 min 16 s |
| `CooldownRateTwo.cfg` | 4 messages, 1 instance, `rate` 2, otherwise the same | no error | 131,458 | 3 min 22 s |
| `CooldownDynamic.cfg` | 3 messages, 1 instance, `rate` 1, the factory returns `None`, 1 or 3 ticks | no error | 417,768 | 8 min 23 s |
| `CooldownKeys.cfg` | 3 messages, 1 instance, 2 keys, `rate` 1, local clock 3 ticks ahead, both APIs | no error | 92,330 | 3 min 6 s |
| `CooldownHelp.cfg` | 3 messages, each a use or a question for help, 1 instance, `rate` 1 and 2, both APIs | no error | 54,510 | 31 s |
| `CooldownRebuilt.cfg` | 3 messages, 2 instances that can get a new slash half, `rate` 1 and 2, `app_commands` only | no error | 632,728 | 22 min 5 s |
| `UpdateEnds.cfg` | 2 tasks, 2 keys, `wait=True`, text only, only `UpdateDropsLimiter` not fixed | no error | 778 | 3 s |
| `AsWritten.cfg` | 3 tasks, 1 instance, 2 keys, nothing fixed | fails (first found: `SlotsAccounted`) | 204 | 3 s |
| `DeletedWhileWoken.cfg` | 3 tasks, 2 keys | fails `LimitRespected` | 5,955 | 4 s |
| `ExtraRelease.cfg` | 3 tasks, 2 keys | fails `LimitRespected` | 3,648 | 3 s |
| `KeyRecomputed.cfg` | 3 tasks, 2 keys | fails `RefusedOnlyWhenFull` | 1,284 | 3 s |
| `KeyRecomputedLimit.cfg` | 3 tasks, 2 keys | fails `LimitRespected` | 7,459 | 4 s |
| `KeyRecomputedHangs.cfg` | 2 tasks, 2 keys, `wait=True` | fails `EveryInvocationEnds` | 6,195 | 4 s |
| `OverrideLeaks.cfg` | 3 tasks, 2 keys | fails `RefusedOnlyWhenFull` | 2,740 | 3 s |
| `UpdateDropsLimiter.cfg` | 3 tasks, 2 keys | fails `LimitRespected` | 1,728 | 2 s |
| `UpdateHangs.cfg` | 2 tasks, 2 keys, `wait=True`, slash only | fails `EveryInvocationEnds` | 5,640 | 3 s |
| `WaiterStarves.cfg` | 3 tasks, 1 key, `wait=True` | fails `EveryInvocationEnds` | 471 | 3 s |
| `OwnRelease.cfg` | 3 tasks, 2 keys | fails `LimitRespected` | 4,244 | 4 s |
| `AfterHookSkipped.cfg` | 3 tasks, 2 keys | fails `HandlerComesLast` | 570 | 2 s |
| `CancelledWaiterLeaks.cfg` | 3 tasks, 2 keys | fails `NoIdleEntry` | 2,395 | 3 s |
| `CancelledFuturesStay.cfg` | 3 tasks, 2 keys | fails `NoDeadFutures` | 2,536 | 3 s |
| `SharedLimiter.cfg` | 3 tasks, 2 instances, 1 key | fails `RefusedOnlyWhenFull` | 514 | 2 s |
| `PendingCancelReleases.cfg` | 3 tasks, 2 keys, everything fixed, but one fix is wrong | fails `LimitRespected` | 7,036 | 3 s |
| `SharedRecord.cfg` | the same, another fix is wrong | fails `SlotsAccounted` | 1,160 | 2 s |
| `ClaimAfterChecks.cfg` | the same, another fix is wrong | fails `SlotsAccounted` | 2,100 | 3 s |
| `KeyStack.cfg` | the same, another fix is wrong, one `Context` | fails `LimitRespected` | 3,772 | 3 s |
| `CooldownAsWritten.cfg` | 3 messages, 2 instances, nothing fixed | fails (first found: `RefusedForAReason`) | 1,054 | 9 s |
| `LastGoesBack.cfg` | 3 messages, 2 instances | fails `CooldownRespected` | 16,519 | 6 s |
| `FactoryRace.cfg` | 3 messages, 2 instances | fails `CooldownRespected` | 22,974 | 7 s |
| `StaleBucket.cfg` | 3 messages, 1 instance, the factory returns `None`, 1 or 3 ticks | fails `CooldownRespected` | 170,945 | 40 s |
| `KeptAlive.cfg` | 4 messages, 1 instance, the factory returns `None`, 2 or 3 ticks | fails `CooldownRespected` | 284,576 | 48 s |
| `ExpiryBoundary.cfg` | 3 messages, 2 instances | fails `CooldownRespected` | 15,686 | 5 s |
| `ExpiryRefuses.cfg` | 3 messages, 2 instances, `app_commands` only | fails `RefusedForAReason` | 28,520 | 5 s |
| `UpdateDropsCooldown.cfg` | 3 messages, 2 instances | fails `CooldownRespected` | 2,359 | 3 s |
| `QueryClock.cfg` | 3 messages, 2 instances, local clock 3 ticks ahead | fails `CooldownRespected` | 3,186 | 8 s |
| `SharedCooldown.cfg` | 3 messages, 2 instances | fails `RefusedForAReason` | 912 | 5 s |
| `HelpSpends.cfg` | like `CooldownHelp.cfg` | fails `RefusedForAReason` | 10,894 | 7 s |
| `HelpFails.cfg` | like `CooldownHelp.cfg` | fails `HelpListsIt` | 12,057 | 6 s |
| `RebuiltForgets.cfg` | like `CooldownRebuilt.cfg` | fails `CooldownRespected` | 57,643 | 10 s |
| `RebuiltShares.cfg` | like `CooldownRebuilt.cfg` | fails `RefusedForAReason` | 92,042 | 12 s |
| `DelayedUse.cfg` | 3 messages, 2 keys, `app_commands` only, everything fixed, a window counts for every message sent in it | fails `CooldownRespected` | 21,808 | 7 s |

### Commands

Run them in this folder. They need Java, `tla2tools.jar` and Python. TLC 1.7.4 and 1.8.0 give the same results.

```
java -XX:+UseParallelGC -cp tla2tools.jar tlc2.TLC -lncheck final -coverage 1 -config CommandConcurrency.cfg CommandConcurrency.tla
java -XX:+UseParallelGC -cp tla2tools.jar tlc2.TLC -lncheck final -coverage 1 -config CommandCooldown.cfg CommandCooldown.tla

python run_all.py "java -XX:+UseParallelGC -cp tla2tools.jar tlc2.TLC"      # all configs, one after another
python mutations.py "java -XX:+UseParallelGC -cp tla2tools.jar tlc2.TLC"    # can the properties fail?
python graph.py "java -XX:+UseParallelGC -cp tla2tools.jar tlc2.TLC"        # write graphs/ after a change; --check compares
```

These need the packages of the tests. All but the last need no Java.

```
python walk.py small            # the library along graphs/, as in tests/
python walk.py undo             # the same without one fix at a time
python walk.py random           # longer random runs
python walk.py random-undo      # the same without one fix at a time
python walk.py full "java -XX:+UseParallelGC -cp tla2tools.jar tlc2.TLC"    # the graphs of all configs with every fix
```

### Is the model empty or too small?

- `-coverage 1` shows that every action is taken, in both models, except four. `Update` does nothing once
  `UpdateDropsLimiter` is fixed, nor does `Query` with `QueryClock`, nor `SlashBodyFails` with `OverrideLeaks` and
  `AfterHookSkipped`, and `NestedInvoke` only does something if it can take
  the slot of the outer invocation. So they are only enabled in the configs that show those mistakes.
- `mutations.py` has 82 wrong versions of the models, with some for each action that belongs to the library. Each is
  checked with the one property that has to notice it. Five are noticed only by a property about what the library stores:
  the last holder gives its slot back twice, two that leave an entry which nobody uses, a cache that is never cleaned, and
  a token counter below -1. A user of the command sees nothing of these. All others break one of the properties about
  what users see.
- Three tasks are one that holds a slot, one that waits and one that arrives. Every bug found needs at most three. With
  `number` 2, two holders and two waiters need four tasks. `FourTasks.cfg` has them and finds nothing new. Tasks repeat
  without end, so runs are not bounded in length.
- Two keys in one cog instance matter for cooldowns too: `reset_cooldown` for one key cleans up the cache of all.
  `CooldownKeys.cfg` has them.
- Two keys are enough for "release under another key", and two instances for "limited by another instance". Once the
  limiters are separate, an instance is like a further key. That is why `TwoInstances.cfg` has as many states as
  `CommandConcurrency.cfg`.
- Three messages show each cooldown bug with `rate` 1. With `rate` 2, `LastGoesBack` needs four: two uses, a late older
  message, and one more use. `CooldownRateTwo.cfg` has them.
- The clock runs for 4 or 5 ticks and `per` is 2 ticks, or 1 and 3 for `dynamic_cooldown`. So one window can end and
  another one begin. A local clock that is 3 ticks ahead makes every bucket look expired after a query.

## Does the library do what the models do?

Questions for help are not in these graphs. `tests/test_ext_commands_help.py` has tests for them. New slash halves are not
steps in them either, since they may change nothing. One of the walks below builds a new half in every state.

TLC only checks the models. `walk.py` checks the step from there to the Python code, within the bounds of the configs that
have every fix. It reads the graph of all states and steps from TLC, and makes real commands take every step of
it, from the initial state on. After each step it compares the state of the library with that of the model. Nothing of the
library is set or replaced, except the clocks: `time.time()` and the library's datetimes give the time of the test.

- Messages, edits and interactions come in as gateway events of a `Bot`. The fakes in `tests/fakes` make each event once.
  Then the walk repeats it with a new ID and time, and calls the library's parser itself, because a connection would
  choose the moment. Checks, converters, hooks, callbacks, error handlers and cooldown coroutines are user code that waits
  until the walk lets it go on, raise or be cancelled.
- The walk decides which task runs next, because the models allow every order. A second test uses the order of a stock
  event loop, with several events in one iteration.
- What Discord, user code and the event loop can do in a state does not come from the steps of the model. Each of these
  things has to be a step that the model allows there, or to change nothing in it, and each step of the model has to be
  one of them.

`tests/test_ext_commands_limits_model.py` does this with seven small graphs in `graphs/`, without Java. `graph.py` writes
them. `test_graph_belongs_to_the_model` only compares a hash in each graph file with the model and the config. So it
notices that one of them was changed, but not that a graph is wrong. `graph.py --check`, which needs Java, is the real
check: it makes the graphs again and compares them. The complete walk is `walk.py full`.

### What is compared

| Model | In the library |
| --- | --- |
| `pc` | Where the coroutine of the task is suspended: at which piece of user code, or in `_Semaphore.acquire` with a future that is pending, done or cancelled. |
| `key`, `sem`, `freed` | While waiting: the semaphore in the frame of `acquire`. Later: that of the key that the user had on arrival, if the user code stopped at a place where the invocation should have a slot. The library's own record of it is not read. |
| `mapping`, `value`, `waiters` | `MaxConcurrency._mapping` of each cog instance, `_Semaphore.value`, and the tasks whose futures are in the queue, in order. |
| `limit`, `wait` | `MaxConcurrency.number` and `wait`. |
| `stamp`, `use` | The time, the user and the bot of the message that the library works on. |
| `bucket` | The cache of each cog instance: `_window`, `_tokens` and `per` of each `Cooldown`, and the later one of `_last` and `_window`, by which the cleanup goes. |

In addition, these have to be right after each step, with their types, so 1 is not `True`:

- the errors that the user is told, with everything in them: `number` and `per` of `MaxConcurrencyReached`, the cooldown,
  `retry_after` and `type` of `CommandOnCooldown`, the texts, and what a wrapped error contains
- what the queries, `acquire` and `release` return
- which messages the cooldown factory is asked about

Exactly one piece of code may run between two awaits, only woken and cancelled waiters can go on by themselves, and no
other task or timer may exist. All expected values come from the model, or from what the walk sent. For keys, the walk
knows the category and the user that it put into the event. `test_key_of_each_bucket_type` has the key of each
`BucketType` written out.

`open`, `now`, `skew` and the `per` of a message are the walk's own input or bookkeeping. TLC checks the properties that use
`open`. After an invocation gave its slot back, the library does not know its key anymore, so the walk remembers it.

### Where the steps differ

The library has fewer or more steps than the models in these places. The comparison covers both.

- **Names of semaphores.** The model numbers them. Two states that differ only in the numbers are one in the walk.
  `graph.py` checks that both have the same steps.
- **Steps that the model does not have.** The model does not know if the code of an override of `prepare` runs or the
  callback, and has no nested invocations and no `update` that changes nothing. The walk makes these as well: the state
  of the model has to stay the same. It also moves the channel to another category, or deletes it, while a slot is held.
  And user code without a slot calls `release`: in the error handler after a refusal, after a failed check and after a
  cancelled wait, in `after_invoke` hooks, and after it gave its slot back. It also does so after `update` has put in a
  new limiter, of which somebody else has a slot, and after a delete of the channel, when its key cannot be computed.
  Where it gives its own slot back, it uses the `Context` or a copy of the message. Before an override calls the
  library, a command that nobody refers to anymore is closed. Python does that at any time when it collects garbage, and
  the code of that command then runs in the context of the current one. All that has to change nothing.
- **Commands with a `Context` of their own.** At the same places, user code also makes a second `Context` for its message
  and invokes the command, or another one with the same limiter. The second invocation fails in a global check, in a check
  of the command or because the command is full, and its error handler calls `release`. That must not free the slot of the
  outer one. For the model, a freed slot looks the same whoever had it, so it needs no step of its own.
- **Global checks.** For every third invocation, the check that waits is a `check_once` of the bot. For a message, it runs
  before the command knows of the invocation. In the model that is the same step as a check of the command.
- **Slots that come late.** User code can protect `acquire` with `asyncio.shield`, in a limiter of its own class or in an
  override of `prepare`. If the invocation is cancelled, `acquire` goes on, and gets a slot for an invocation that is over.
  An override can also protect all of `super().prepare`. Then the invocation can be cancelled in a check, and asks for the
  slot after its end.
  The model does not have that. The walk makes it with a limiter that nothing else uses, next to the commands that it
  follows, and that limiter has to be empty afterwards. So it is one fixed order of events and not all of them.
- **Text or slash.** The model picks the route when an invocation fails, the user when it begins. The walk knows the
  route, and takes the steps of both.
- **Failed callbacks.** In the model the error handler of a slash command can come after every `after_invoke` hook. The
  walk knows whether the callback or the hook failed, and so whether the error handler has to come.
- **Two steps at once.** A slash invocation that is cancelled before its callback, or fails there with something that is not
  a `CommandError`, has no error handler to wait for. That is the failure and `ErrorHandled` in one. A fixed `app_commands.checks.cooldown` has no
  coroutine for the factory, so `AppKeyKnown` and `AppFactoryDone` are one. If an override of `prepare` calls `acquire`
  itself, all that it does with the slot belongs to `body`, so the acquisition and `PrepDone` are one. Nothing else can
  run between two such steps, and the model allows them in a row.
- **Queries.** `is_on_cooldown` and `get_cooldown_retry_after` are no steps of the model with every fix. The walk asks both
  in each state, for each user and each time of a message, and the cache has to be the same afterwards.
- **Unused buckets.** A reset leaves a `Cooldown` with all its tokens. The walk treats it as no bucket. If the
  next use did not replace it, the length of that window would be wrong.
- **Any order.** A stock loop runs a woken waiter within a few callbacks. The walk also takes the longer orders, so what it
  shows is more than asyncio needs.

### The complete walk

The graphs of all configs that have every fix, with TLC 1.8.0 and Python 3.14. The library made every step of
every graph, and nothing else.

| Config | States of TLC | Steps of TLC | Different states | Different steps | Taken | Walks | Moves | Time |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `CommandConcurrency.cfg` | 82,670 | 668,586 | 28,424 | 206,712 | all | 20 | 15,580,021 | 2.7 h |
| `FourTasks.cfg` | 208,692 | 1,968,800 | 51,702 | 458,472 | all | 20 | 9,920,151 | 2.4 h |
| `TwoInstances.cfg` | 82,670 | 668,586 | 28,424 | 206,712 | all | 20 | 15,580,021 | 3.2 h |
| `CommandCooldown.cfg` | 357,352 | 2,121,288 | 357,352 | 1,791,712 | all | 20 | 26,327,768 | 2.8 h |
| `CooldownRateTwo.cfg` | 131,458 | 797,208 | 131,458 | 765,908 | all | 10 | 11,043,778 | 65 min |
| `CooldownDynamic.cfg` | 417,768 | 2,433,956 | 417,768 | 2,302,396 | all | 6 | 22,875,282 | 42 min |
| `CooldownKeys.cfg` | 92,330 | 566,617 | 92,330 | 468,811 | all | 5 | 7,197,834 | 45 min |

The rows of `CommandConcurrency.cfg`, `FourTasks.cfg` and `TwoInstances.cfg` are from before the fix for
`AfterHookSkipped`, which changed these graphs: now the error handler of a slash command never has the slot. With that fix
the library has made every step of the small graphs of `tests/`, but the complete walk was not repeated.

States and steps are "different" if more than the numbers of semaphores differs. A step counts once for each action, task
and result. A move is one thing that the walk makes happen: many are needed again to get somewhere. Times are the sum of
all walks, which ran in parallel on two busy PCs, one of them half as fast.

Each part of a graph, that is one limit and `wait` or one API, `rate` and clock, is walked several times, with commands
that are made in different ways:

- a hybrid command with the decorator below `@command`, and a hybrid group with it above
- a plain `Group`, which has its own branch in `Group.invoke`. It has no slash route, so the steps of that route are left
  out.
- an override of `prepare` that calls `acquire` itself. The library's part of `prepare` does not run, so no task ever stops
  in `prep`.
- the same with another command that has the same limiter object, and is invoked while the first one has a slot
- one `Context` for all invocations by message, which end in every order. Each has a message, arguments and a command of
  its own, so they only share the object and what the library stores in it.
- `cooldown` and `dynamic_cooldown`. With the fixed `app_commands.checks.cooldown`, no message ever stops in `factory`.

The other walks take the steps that are left out there. In the graphs of `CommandConcurrency.cfg` and `TwoInstances.cfg`,
the first walk also makes each possible move in each combination of a state, the routes of all tasks, and whether their
callbacks have started. In each of the two that is 3,436,140 moves in 242,076 combinations. With four tasks this would take
many hours, so `FourTasks.cfg` is walked until each step is taken.

### Can the walk fail?

`walk.py undo` takes one fix out of a copy of the library and walks the small graphs. `walk.py random-undo` does the same
with the random tests below.

Each of the 13 fixes is noticed by both. The first mismatch in the walk that finds one soonest:

| Fix taken out | Walks that notice, of 23 | First at | What differs | Random runs that fail, of 36 |
| --- | --- | --- | --- | --- |
| `DeletedWhileWoken` and `WaiterStarves` | 6 | step 96, the holder fails and a waiter is woken | no entry, a free slot | 6 |
| `ExtraRelease` | 12 | step 46, a slash command fails without a slot | the running command loses its slot | 8 |
| `OverrideLeaks` | 14 | step 31, an override fails | the entry stays, without a free slot | 12 |
| `KeyRecomputed` | 14 | step 23, `prepare` fails after the key changed | the entry of the old key stays | 12 |
| `UpdateDropsLimiter` | 12 | run 0, the first `update` | the command has no cooldown or no limiter | 21 |
| `SharedLimiter` | 12 | run 3, the first accepted use | the other cog instance has a bucket too | 10 |
| `LastGoesBack` and `KeptAlive` | 9 | run 25, a query by another user | the bucket is gone too early | 19 |
| `QueryClock` | 4 | run 0, `is_on_cooldown` before any use | the cache has a bucket | 10 |
| `ExpiryBoundary` | 9 | run 25, a query at the end of a window | the bucket is still there | 24 |
| `StaleBucket` | 4 | run 187, the key is known after the cooldown ended | the old bucket is used, instead of asking the factory | 8 |
| `FactoryRace` | 4 | run 53, the second factory is done | its cooldown replaces the first one | 8 |
| `CancelledWaiterLeaks` | 6 | step 58, a cancelled waiter runs | its future is still in the queue | 6 |
| `AfterHookSkipped` | 12 | step 236, the callback of a slash command is cancelled | the invocation is over, without its after hook | 8 |

A step is one move of a concurrency walk. A cooldown walk consists of runs from the beginning, because time does not go
back. `undo.py` also has parts of the fixes, for example `QueryClock` for each of the three methods, and other mistakes.
Each is noticed by the walk or by the random runs, most by both:

- The small walks miss one: that a cooldown whose window ends exactly now still refuses. 2 of the random runs notice it.
- The random runs miss five: a slash command that fails and gives its slot back but runs no `after_invoke` hooks, a waiter that is cancelled after it was woken and leaves its entry behind, `app_commands`
  checks that never remove old buckets, a `release` with a copy of the message that finds nothing, and one that raises an
  error if the key cannot be computed. They never release with a copy, and they accept every error of the library's own
  types.

`DeletedWhileWoken` cannot be taken out alone, because handing the slot over fixes it as well.

Four of the simpler fixes from above that are wrong are noticed as well. The fifth, claiming the record after the checks,
needs a check that calls `prepare` of its own command. The walk has none; `tests/test_ext_commands_limits.py` tests it.

### Beyond the bounds

`tests/test_ext_commands_limits_fuzz.py` uses the library at random: up to 12 tasks, 4 keys, 2 cog instances and limits up
to 4, and thousands of messages with 4 users, `rate` up to 4 and several lengths. Some cooldowns are for everybody
(`BucketType.default`). The library does not keep those in the cache, and the models do not have them. The oracle is the
list of properties above, computed from what was accepted, refused, asked and running, not from the model or the library's
buckets. Events come in bursts in the order of a stock event loop. The runs are the same each time. `LIMITS_LONG=1` makes
more and longer ones.

### Differences that were found

Mistakes in the models, which are corrected:

- `CommandCooldown` cleaned the caches of all cog instances. Each command only cleans its own. The walk found this.
- `CommandConcurrency` lost a slot if `update` removed the limiter while an invocation held it, even with the fix for
  `OverrideLeaks`. The record of that fix knows its limiter, so the slot is given back. Reading the code showed this. Now
  `UpdateHangs.cfg` leaves out `ExtraRelease`, and `UpdateEnds.cfg` shows that nobody waits forever with it.
- `CommandCooldown` measured the end of a bucket from its last use, like the library, and its properties used the bucket.
  So neither TLC nor the walk noticed `KeptAlive`. A review found it. The properties do not use the bucket anymore.

Mistakes in earlier versions of the fixes, which are corrected:

- An error handler that calls `release` after a refusal, a failed check or a cancelled wait freed the slot of somebody
  else. The walk calls `release` there now.
- If Python collected a command that waited for something nobody refers to, the command that ran at that moment lost track
  of its slot. The slot was never given back. The walk found this once by chance, and now closes such a command itself.
- `reset_cooldown` did nothing if the window was over and the factory returned `None` for its message. TLC found this. A use
  from the old window that was still waiting in a check was then refused.
- `release` with the `Context` of a use without a slot raised an error if its key could not be computed anymore, for
  example because the channel was deleted. On `6a4a72e4` it raises that too, but now it does nothing. The walk found this.
- A review found these three, and the walk has them now: a nested command that was refused freed the slot of the outer
  one, so did one that failed a global check with the slot of somebody else, and a slot that came to a shielded `acquire`
  after the end of its invocation was lost.

A mistake in the walk, which is corrected: message IDs have 22 bits for a serial number, and the walk sends more messages
than that. Then the number ran into the time of the message, and the walk stopped at "a time that nobody asked for". Now
each millisecond has serial numbers of its own.

### What the walk does not show

- Anything beyond the bounds of the configs. The random tests go further, but only try some runs.
- What the models leave out: see "Left out".
- Keys other than users for cooldowns, and other than categories for `max_concurrency`. Another test has the keys of each
  type, but not together with waiting, cooldowns or failures.
- A check that calls `prepare` of its own command, and an override that calls it with another `Context` or in another
  task. `tests/test_ext_commands_limits.py` tests these.
- User code that replaces `ctx.message`. `tests/test_ext_commands_limits.py` tests this.
- Cases in which the library does not promise the right result, see "Known limits". The walk leaves these out:
  - User code without a slot calls `release` with a `Context` that other invocations use too, so nobody can say whose slot
    is meant.
  - User code calls `release` with the bare message instead of the `Context`: without a slot, or in a nested command with a
    `Context` of its own. That can free a slot that somebody acquired by hand, or the one of the outer command. Or
    `acquire` by hand is refused, and `release` follows.
  - User code acquires further slots by hand besides the one of its invocation. A nested command with another `Context` of
    the same message can release those.
  - User code releases the slot of its invocation and acquires another one for the same `Context`. The end of the
    invocation gives that one back, for example if a `before_invoke` hook does this and then fails, as on `6a4a72e4`.
  - An override of `Command.invoke` calls `prepare` and `hooked_wrapped_callback` itself, and `update` replaces the limiter
    in between. The slot of the old one is lost.
  - An override of `prepare` acquires a slot and also calls `super().prepare`. It has to release the second one itself.
  - An override of `prepare` that is written out goes on in a task of its own, and calls `acquire` or `super().prepare` for
    the first time after the end of the invocation. The slot stays taken.
  - User code calls `release` with another object for the message, such as a copy, after the key has changed. Only the end
    of a use that acquired its slot with a copy of its own message still finds it.
  - A subclass of `MaxConcurrency` acquires a slot for somebody else while `Command.prepare` calls its `acquire`.
- Uses that are handled so late that somebody else's use after the end of the window has thrown their cooldown away. The
  model allows that, and `DelayedUse.cfg` shows it.
- That user code which really waits for something, such as a network answer, behaves like the user code of the walk.

## A use of a subcommand

`!root sub leaf` runs up to three commands: `root` and `sub` are groups, `leaf` is a command in `sub`. A group runs its own
callback before its subcommand, or only if there is no subcommand (`invoke_without_command`). Each of the three has its own
checks, slot, converters, hooks and callback, and the use can wait in each of them.

While it waits, other code can change the groups. Most of all, an unload or a reload of their extension takes all subcommands
out of them. `bot.py` does that so that the old `setup` can add them again if a reload fails
(`ExtGroupKept.cfg` of [extension-lifecycle](../extension-lifecycle/README.md)). A use that is under way still has the old
group, and looked for its subcommand there.

The rule is that **a use goes on with the version of the commands that it began with**. That was the case for a command
without subcommands, and for a callback that runs already. It is the simplest rule that gives an answer to everybody who
waits. The other ways are to end the use, which would lose messages whenever a bot is updated, or to wait for the new version,
which never comes after an unload (`UseWaitsForReload.cfg`).

`GroupUse.tla` has one use, every set of subcommands, and both kinds of each group. A subcommand can be replaced by another
one with the same name. The model has no other uses, so waiting for a
slot is one more wait like those in checks and converters.

| Property | Meaning |
| --- | --- |
| `KeepsItsVersion` | A group finds the subcommand that it had when the bot found the root, and not another one with the same name. |
| `FindsAddedOnes` | A group also finds a subcommand that was added while the use waited, for example by a `before_invoke` hook. |
| `CallerHears` | If the task was cancelled, whoever awaits `bot.invoke` gets a `CancelledError`. |
| `NothingAfterCancel` | After that no other callback begins. |
| `CompletionIsTrue` | `on_command_completion` is only called if the task was not cancelled. The docs say "if the command succeeded". |
| `CancelIsNoError` | A cancelled use is not reported as an error of the command. |
| `UseEnds` | Liveness: the use ends. |

| Bug | What happens | Where (in `discord/`), at `42bdac57` | Trigger | Config |
| --- | --- | --- | --- | --- |
| `QueuedUse` | The group's own callback runs instead of the subcommand, or after it nothing. The use counts as completed. With `invoke_without_command`, `!tag delete x` answers like `!tag` with the argument `delete`. | `ext/commands/core.py:1838`, `1872` | The extension is unloaded or reloaded while a use waits before its subcommand is looked up: in a check, a converter or hook of the group, or for its turn with `wait=True`. For a nested group also while the callback of the outer one runs. | `UseQueued.cfg` |

**Fix:** `Bot.get_context` notes in the `Context` what is in the group and the groups below it. `Group.invoke` and
`Group.reinvoke` look there first, and then in the group as it is now. If a bot has a `get_context` of its own, `Bot.invoke` notes
it before its first check. `Group.invoke` and `Group.reinvoke` do it if the group is called in another way. Three other ways
don't work, and have a config:

- Each group notes it when it begins itself (`KnowsLater`). Then an unload during the checks of the bot, or during the
  callback of the outer group, still empties it.
- Look only at the note (`OnlyKnown`). Then a subcommand that a hook adds for this use is not found.
- Look into the group first, and then at the note (`GroupFirst`). Then a use runs another subcommand than the one that it began
  with if that was replaced.

So `remove_command` on a group doesn't stop a use that began before it. That is the same rule: nobody can tell the two apart,
because an unload takes the subcommands out with it, too. `Context.reinvoke` stays with that version as well, however much later
it is called. The command of the `Context` is the old one then, too.

### A cancelled use

| Bug | What happens | Where (in `discord/`), at `42bdac57` | Trigger | Config |
| --- | --- | --- | --- | --- |
| `HidesCancel` | The use goes on with the subcommand, and counts as completed, although `ctx.command_failed` is true. Whoever awaits `bot.invoke` or `bot.process_commands` is told that it returned. So a `tasks.loop` that runs commands goes on after `cancel()` (see `CommandSwallows` in [tasks-loop](../tasks-loop/README.md)), and `asyncio.wait_for` and `asyncio.timeout` report no timeout. When the program ends, `asyncio.run` cancels each task once and waits for it, so it waits for a subcommand that only begins then. | `ext/commands/core.py:369`, `265` | The task is cancelled while the callback waits. In checks, converters and hooks it did end the use. | `UseAfterCancel.cfg`, `UseCompletes.cfg`, `UseHidesCancel.cfg` |

**Fix:** the wrapper of the callback (`hooked_wrapped_callback`) raises the `CancelledError` after the clean-up: the slot is given
back, the `after_invoke` hooks run, and `ctx.command_failed` is set. `Group.invoke` and `Bot.invoke` then do the right thing by
themselves. The wrapper of error handlers (`wrap_callback`) does not catch it anymore either.

- **If the clean-up fails**, for example in an `after_invoke` hook, its error is logged and the `CancelledError` is raised. Raising the error
  would hide the cancellation again, because `Bot.invoke` takes a `CommandError` for that of the command and returns.
- **The callback awaited another task, and that one was cancelled.** This is treated in the same way: the `CancelledError` reaches
  the caller, no subcommand runs, and neither `on_command_completion` nor `on_command_error` is called. The callback did not
  finish, so it is no success. A `tasks.loop` that runs such a command ends, and nothing is logged, as for any other
  `CancelledError` in a loop. The two cases look the same to the library: Python 3.10 has no `Task.cancelling`. It is also
  what slash commands, `Context.invoke`, `Context.reinvoke` and plain asyncio do. A command that wants something else catches
  `CancelledError` itself.
- **An error handler is cancelled.** The caller gets the `CancelledError`, too. The `cog_command_error` of the cog doesn't run after
  a cancelled handler of the command. `on_command_error` is still called, because the command did fail.
- **Commands of messages.** `on_message` runs in a task of the client, which ends quietly if it is cancelled. So nothing new is
  logged. Code in an `on_message` after `await bot.process_commands(message)` doesn't run anymore in these two cases.
- **Left as it is:** `Context.reinvoke(call_hooks=True)`, and the slash use of a hybrid command. There, an error of an
  `after_invoke` hook still replaces the cancellation.

Stopping the group quietly (`StopsQuietly` in `UseHidesCancel.cfg`) is not enough: no subcommand runs then, but the caller is still not
told.

### Configs

| Config | What it shows | Expected result | Distinct states |
| --- | --- | --- | --- |
| `GroupUse.cfg` | 3 changes of the commands, 1 cancellation, 1 failure, every bug fixed | no error | 38,770 |
| `UseAsWritten.cfg` | nothing fixed | fails (first found: `KeepsItsVersion`) | 843 |
| `UseQueued.cfg` | without the fix for `QueuedUse` | fails `KeepsItsVersion` | 781 |
| `UseKnowsLater.cfg` | each group notes its subcommands when it begins | fails `KeepsItsVersion` | 783 |
| `UseOnlyKnown.cfg` | the group as it is now is not looked at | fails `FindsAddedOnes` | 1,024 |
| `UseGroupFirst.cfg` | a group looks at what it has now first, and then at the note | fails `KeepsItsVersion` | 2,108 |
| `UseWaitsForReload.cfg` | a use waits while the extension is unloaded | fails `UseEnds` | 34,471 |
| `UseAfterCancel.cfg` | without the fix for `HidesCancel` | fails `NothingAfterCancel` | 7,950 |
| `UseCompletes.cfg` | the same | fails `CompletionIsTrue` | 3,289 |
| `UseHidesCancel.cfg` | the same, and the group stops quietly | fails `CallerHears` | 2,906 |
| `UseReportsCancel.cfg` | the cancellation is also reported as an error | fails `CancelIsNoError` | 92 |

`tests/test_ext_commands_group_use.py` uses the library: an extension with three levels is unloaded, reloaded, reloaded with
an error, or loses its subcommands, while a use waits in each of five places. Or a subcommand is replaced by another one.
`tests/test_ext_commands_cancelled.py` cancels uses.

`tests/test_ext_commands_group_use_model.py` replays 400 random behaviors of the model with the library. After each step it
compares where the use waits, which callbacks ran, which subcommand the group found, how the use ended, what was reported, which
version the bot has, and what is in the old groups. `UseTraces.cfg` has the setup. After a change of the model, make the
behaviors again:

```sh
python use_traces.py "java -cp tla2tools.jar tlc2.TLC"
```

Left out: `ctx.invoke`, which calls one callback and no subcommand, and the slash use of a hybrid group. Discord names
the subcommand there, and the library holds it from the start.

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

- The case that `SentBefore` stands for is allowed, not solved. See "Known limits".
- `after_invoke` hooks and error handlers do nothing in the model except take time, and give the slot back. Whether the
  callback failed is not in the state either, so the model would not notice a hook that is skipped only then if the slot is
  given back. The walk does.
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
