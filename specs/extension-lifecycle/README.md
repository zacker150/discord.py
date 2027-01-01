# Extension and cog lifecycle

An *extension* is a Python file that adds features to a running bot. A *cog* is a class inside it that
groups commands and event listeners. The bot can load, unload and hot-reload extensions while it runs.
This folder checks that machinery with TLA+ and its model checker TLC, which tries every order of events.

Code covered:

- `discord/ext/commands/bot.py`: `load_extension`, `unload_extension`, `reload_extension`,
  `_load_from_module_spec`, `_remove_module_references`, `_call_module_finalizers`, `add_cog`, `remove_cog`, and `can_run`,
  which runs the checks for all commands.
- `discord/ext/commands/cog.py`: `Cog._inject`, `Cog._eject`, `Cog._get_limits`, `Cog._set_limits`, and the
  hooks `cog_load` and `cog_unload`.
- `discord/app_commands/tree.py`: `add_command`, `remove_command`, `_remove_with_module`.
- `discord/ext/commands/core.py`: how a group forgets its subcommands.
- `discord/ext/commands/hybrid.py`: how a hybrid command and its slash half belong together.

## What is promised

- `reload_extension`: "if an operation fails mid-reload then the bot will roll-back to the prior working state".
- `extensions.rst`: after a failed reload "the bot will pretend as if the reload never happened".
- `unload_extension`: "all commands, listeners, and cogs are removed from the bot and the module is un-imported".
- `add_cog`: raises `ClientException` when "a cog with the same name is already loaded".
- `remove_cog`: "All registered commands and event listeners that the cog has registered will be removed as well".

## Result

The original library, commit 6a4a72e4, has 21 bugs here. All were reproduced with the real library. All of them are
fixed. `RollbackNames` came later: in the original library an updated subcommand always
left its old aliases behind, and since that was fixed, it still did after a failed reload. `RollbackLimits` came with the
change that gave each cog object its own cooldowns and limits. It is fixed too.

## What is modeled

Two models, because one with every detail is too large to read. In both, one event loop thread runs all tasks. A task
gives it up only when a *hook* suspends. A hook is code of the bot's author: `setup`, `teardown`, `cog_load` or
`cog_unload`. So one step of a model is what Python runs from the end of one hook to the start of the next. A hook may
return, raise, or be cancelled. `cog_unload` and `teardown` may raise too, but the library ignores that, so it equals
returning.

- `CogRegistration.tla`: `add_cog` and `remove_cog` for single cogs. It has every part of a cog: text command, hybrid
  command, slash commands (global, for one guild, and the group of a `GroupCog`), listener and bot-wide check. The main
  program may own a slash command with a clashing name, and may turn the slash half of the hybrid command off with
  `update(with_app_command=False)`. Then the command has none, but the bot keeps the one that was registered. Any other
  `Command.update` changes that one in place. In the configs about uses, somebody uses a command meanwhile: one of
  the main program, or a slash command in the group of the `GroupCog`. Each check for all commands runs, one after the
  other, and then the callback. Each of them may wait. The model leaves out extensions and modules.
- `ExtensionLifecycle.tla`: load, unload, reload and `close`, with `bot.extensions`, `sys.modules` and one submodule per
  extension. A cog is only "registered" or "not registered". Each extension has a command group at module level. A
  decorator adds one subcommand with an alias to it, and `setup` adds another one. In `ExtOthers` the main program also
  gives the first one other aliases with `Command.update`, and then removes it, and gives the second one another name, all
  at any moment. In `ExtUses` people use a command of a cog in `A`, which allows one use at a time. Extension `A` has two
  cogs. `B` replaces one of them with `override=True`. `N` is nested: its module is a submodule of `A`. It leaves out the
  parts of a cog, cooldowns, and `add_cog` and `remove_cog` calls from outside an extension, except those of `close`.

The constant `Fixed` lists the bugs that count as fixed. With an empty set the models describe the original library.


## Properties

| Property | Model | Meaning |
|---|---|---|
| `AllOrNothing` | both | A cog, or an extension, that nobody works on is there completely or gone completely |
| `SuccessLasts` | Cog | After a successful `add_cog` the cog stays until somebody removes it |
| `HooksPaired` | Cog | A cog whose `cog_load` finished gets `cog_unload` when it isn't registered any more |
| `OthersUntouched` | Cog | The main program's slash command survives until `override=True` replaces it |
| `LastSuccessWins` | Ext | An extension is what the last successful operation left. A failure changes nothing, unless a hook also fails in the roll-back. A cancelled reload leaves the extension unloaded |
| `GroupsIntact` | Ext | The command groups of a loaded extension have their subcommands |
| `RemovedForGood` | Ext | A subcommand that the main program removed has no alias left |
| `LimitRespected` | Ext | One version of a command never has more uses at a time than it allows, also if a reload to the next version fails |
| `OwnCode` | Ext | A module and its `setup` use the submodule of their own version |
| `RegisteredChecksRun` | Cog | A use of a command gets past no check for all commands that the bot had all the time |
| `RemovedChecksRun` | Cog | Nor past one that was removed after the first check of its list had begun |
| `OnlyLoadedCogs` | Cog | Nobody uses a command of a cog before its `cog_load` has finished |
| `UseHooksPaired` | Cog | A use runs both `cog_before_invoke` and `cog_after_invoke` of its cog, or none of them |
| `LastHelp` | Ext | The bot has the help command that was set last, without those of extensions that are unloaded or have failed to load. "None" counts as one, too |
| `LastHelpAtRest` | Ext | The same, but only while no operation goes on |
| `CancelIsRaised` | both | A task that was cancelled ends as cancelled |
| `EveryoneFinishes` | both | Every operation ends, even if a hook of another task never returns |
| `UsesEnd` | Cog | Every use of a command ends |
| `CancelEnds` | Ext | A cancelled operation ends, if only `setup` and `cog_load` can hang |
| `SecondCancelEnds` | Ext | An operation that was cancelled twice ends, no matter which hooks hang |

The last four are liveness properties. They assume that a started task gets to run, and that every hook, check and callback
ends in the end, except the hooks of the task named by `Hang`. `HangIn` says which of its hooks may never return.


## Bugs

Lines are those of the original library. "Config" fixes every bug except this one. Each fixed bug has tests that fail
without its fix. `CogGroupLeak` leaves out the fix of `EarlyGroup` too, which would hide that bug.

| Name | What goes wrong | Trigger | Where | Severity | Violates | Config |
|---|---|---|---|---|---|---|
| `Overlap` | A successful load is wiped, or a successful reload is reverted to the old version | Two operations on one extension overlap, for example `!reload` typed twice | `bot.py` 956, 1041, 1088 | high | `OwnCode`, `LastSuccessWins` | `ExtOverlap` |
| `RollbackNewCode` | The roll-back runs the old `setup` with the new, broken submodule. The extension is lost | A failed reload, if `setup` itself imports a submodule | `bot.py` 1148-1152 | high | `OwnCode` | `ExtRollbackNewCode` |
| `InjectNoUndo` | Commands, listeners and the bot-wide check of a failed cog stay. The check can block every command | A slash command of the cog has a name that is taken | `cog.py` 709-751, `bot.py` 262 | high | `AllOrNothing`, `HooksPaired` | `CogInjectNoUndo` |
| `RemoveByName` | Cleaning up a hybrid command deletes a slash command of another cog | A hybrid command fails to load because its name or alias is taken | `bot.py` 273-287 | high | `OthersUntouched` | `CogRemoveByName` |
| `LiveChecks` | A use of a command skips a check that the bot still has, often one for permissions | A check for all commands is removed while it or an earlier one runs, for example with its cog. Or it removes itself. The same for a check of one command | `bot.py` 500, `core.py` 1323, `hybrid.py` 490, 493, `app_commands/commands.py` 916, 1027, 1323 | high | `RegisteredChecksRun` | `CogLiveChecks` |
| `EarlyGroup` | Slash commands of a cog run before the cog is ready. `cog_before_invoke` is skipped, and `cog_after_invoke` can still run | A `GroupCog` is loaded or reloaded while the bot is online, and somebody uses its slash commands during `cog_load` | `bot.py` 806-809 | high | `OnlyLoadedCogs`, `UseHooksPaired` | `CogEarlyGroup`, `CogEarlyGroupHooks` |
| `GroupNotRemoved` | `remove_cog` looks for the slash group under the cog's name. The group stays, and a command with the cog's name is deleted | The group's name differs from the cog's, which is the default, or the group is for a guild | `bot.py` 892-898 | medium | `AllOrNothing` | `CogGroupNotRemoved` |
| `GroupEmptied` | Command groups of the extension come back without their subcommands, as text and as slash commands | A failed reload, if decorators at module level add the subcommands | `bot.py` 922 | medium | `GroupsIntact` | `ExtGroupEmptied` |
| `CancelLoad` | Cogs, listeners and the module stay, but the extension isn't listed | A load or reload is cancelled in `setup` or `cog_load`, for example by a timeout | `bot.py` 974 | medium | `AllOrNothing` | `ExtCancelLoad` |
| `CancelUnload` | Half of the extension stays | An unload or reload is cancelled in `cog_unload` | `bot.py` 911, 1041 | medium | `AllOrNothing` | `ExtCancelUnload` |
| `AddCogRace` | Both calls succeed. Listeners and checks of the first cog can never be removed | Two `add_cog` calls with one name overlap, and the cogs have no commands | `bot.py` 797-810 | medium | `AllOrNothing`, `SuccessLasts` | `CogAddCogRace` |
| `RenamedKept` | The extension is lost, or a renamed subcommand still works after the unload in a group that outlives it | A subcommand with an alias was renamed with `Command.update`. Then a reload fails, and `setup` adds the subcommand to its group | `core.py` 1352-1356 | medium | `LastSuccessWins` | `ExtRenamedKept` |
| `RollbackNames` | `remove_command` of a group leaves an alias behind, which still runs the removed subcommand | A failed reload, then `Command.update` gives the subcommand another name or other aliases, and then it is removed | not in the original library | low | `RemovedForGood` | `ExtRollbackNames` |
| `RollbackLimits` | A command with `max_concurrency` runs too often at once, and a cooldown starts again | A reload fails while a command of a cog runs or has a cooldown | not in the original library | medium | `LimitRespected` | `ExtRollbackLimits` |
| `RollbackRemnants` | Cogs of the old version stay, but the extension isn't listed | The old `setup` fails in the roll-back | `bot.py` 1148 | medium | `AllOrNothing` | `ExtRollbackRemnants` |
| `SubmodulesKept` | The next load uses an old submodule, even after the file was corrected | The extension's module raises while it is imported | `bot.py` 962-970 | medium | `AllOrNothing` | `ExtSubmodulesKept` |
| `NestedStrip` | `p.child` loses its cogs but is still listed as loaded | `p` is unloaded or reloaded while `p.child` is loaded as an extension | `bot.py` 911-954 | medium | `AllOrNothing` | `ExtNestedStrip` |
| `GroupLeak` | The slash group of a `GroupCog` stays, so adding the cog again fails | `cog_load` raises or is cancelled | `bot.py` 806-809 | medium | `AllOrNothing` | `CogGroupLeak` |
| `StickyGuild` | A global slash command stays after `remove_cog` | The cog has a guild slash command before it | `cog.py` 763 | medium | `AllOrNothing` | `CogStickyGuild` |
| `StaleSnapshot` | An unload removes a cog of another extension | While `A` unloads, `B` replaces one of `A`'s cogs | `bot.py` 914-916 | low | `AllOrNothing` | `ExtStaleSnapshot` |
| `SwallowedCancel` | The task goes on as if it wasn't cancelled | Cancelled in `cog_unload` after a failed `add_cog` | `cog.py` 726-729 | low | `CancelIsRaised` | `CogSwallowedCancel` |
| `HelpStays` | `Context.send_help` goes on running the help command of the extension. Its `!help` stays too, unless the class overrides `command_callback` | An extension whose `setup` sets `bot.help_command` is unloaded, or fails to load | `bot.py` 911-949 | medium | `LastHelpAtRest` | `ExtHelpStays` |
| `GuildArguments` | The call raises `TypeError`, but the cog's listeners and checks stay, or the cog is gone from `bot.cogs` | `add_cog` or `remove_cog` gets both `guild` and `guilds` | `bot.py` 797, 884 | low | - | test only |

## Fixes

Seven mechanisms fix all of the bugs. The models check the library with all of them, and other designs that don't work.

| Mechanism | What it does | Fixes |
|---|---|---|
| One undo for a cog | `Cog._inject` and `Cog._eject` share one function that removes what the cog added, by object and not by name. The slash half of a hybrid command is found by the command it was made for, so it is also removed after `update(with_app_command=False)`, when the command doesn't have it any more. A hybrid command that fails to register removes its own text half. Wrong arguments are refused before anything changes | `GroupLeak`, `GroupNotRemoved`, `InjectNoUndo`, `RemoveByName`, `StickyGuild`, `SwallowedCancel`, `GuildArguments` |
| Clean-up runs to the end | Each step runs even if the one before it failed or was cancelled. Then the cancellation is raised, or else the first error. A second cancellation also ends the hooks that are left. If the old `setup` fails in a roll-back, its error is raised | `CancelLoad`, `CancelUnload`, `RollbackRemnants` |
| Names have an owner | A name that is being worked on is refused to others. A module belongs to the nearest extension that contains it. A cog is removed only if it still has the name | `Overlap`, `AddCogRace`, `StaleSnapshot`, `NestedStrip` |
| The old version stays usable | A failed load or reload restores `sys.modules`, and a roll-back does so before the old `setup` runs. After `setup`, the roll-back puts back the subcommands that `setup` didn't add, and the group learns their names again. An unload empties groups by the names that they have, not by those of the commands | `RollbackNewCode`, `SubmodulesKept`, `GroupEmptied`, `RollbackNames`, `RenamedKept` |
| A cog that a roll-back adds goes on with the limits of the old one | `add_cog` gives it the cooldowns and limits of the old cog of the same class and name, before anybody can use it. The commands are matched by their callbacks | `RollbackLimits` |
| A cog is added after `cog_load` | Nothing of a cog is in the bot before that. All of it is added then, without a wait in between | `EarlyGroup` |
| A use has its own copy of each list of checks | It is made when the first check of that list begins | `LiveChecks` |

`HelpStays` has a fix of its own. Its rule is: the bot has the help command that was set last, of those whose extensions are
all still there, and a roll-back counts as if the extension had never been away.

The bot has a record of who has set its help command, in order, and `None` is an entry like any other. When an entry is made, it
is decided which extensions it goes with: the one whose load or reload sets it, and the one that has its class, if that is loaded or
busy then. What an unload sets belongs to whoever unloads the extension. The main program's entries go with nobody, unless the class is from an extension.

- An extension that is unloaded, or fails to load, takes its entries with it, and the bot has the last one that is left. It is the
  same object with the same names, in the cog that has the name of its old one. The callback of the command doesn't matter, as it
  can come from a base class.
- If the main program imports a class itself and sets a help command with it before the extension of that module is loaded, then
  the help command is the main program's. It stays if the load fails, and also after an unload. The load makes another copy of the
  module, so the class isn't from the extension that is unloaded. If it is set while the extension is loaded, it goes with the
  extension.
- The entries go after the `cog_unload` of the cogs, and before `teardown`. What `teardown` or `cog_unload` sets in an unload stays
  if its class is from elsewhere, or if it is `None`. After a failed load, nothing that they set stays.
- During a reload, the entries of the old version stay in the record, but the bot doesn't have them. So an unload of their other
  extension still removes them. If the reload fails, they count again, at their old places.
- What the old `setup` sets in a roll-back replaces what it had set before, at that place, or else at the place where the load
  began. It goes on with the cooldown and `max_concurrency` limit, like the commands of a cog. So a help command that somebody has
  set after the extension stays, although `setup` has run again.
- An entry is dropped if it can't be the last one again, because a later one stays at least as long. So one of the main
  program removes all before it, and an extension has at most one that is only its own, or two after a roll-back whose `setup`
  sets two. The record doesn't grow with each reload, and keeps nothing of an extension that is gone.

Three simpler designs were rejected:

- `ExtHelpLost`: without the record, the help command of the main program is lost when an extension sets one and then fails.
- `ExtHelpSnapshot`: an operation remembers the help command from before it, and gives it back if the bot has none when it
  fails. But it can be another extension that has set `None` meanwhile, and that one works.
- `ExtHelpHeld`: a reload takes the entries of the old version out of the record until it has ended. If an entry goes with two
  extensions and the other one is unloaded meanwhile, then a failed reload brings back a help command whose extension is gone.

In the model, an extension sets the help command only in `setup`. Its class is from the extension, or in `ExtHelpShared` and
`ExtHelpHeld` from another one that is there. Only the tests cover the other cases. `tests/test_ext_commands_help_orders.py` takes
two extensions and the main program through 1,600 random cases, which are the same in each run. It compares the bot with the
rule after each step. In these, hooks set help commands, `setup` loads a third extension, and the main program uses classes
of extensions before and after they are loaded.

`Command.update` changes the slash half of a hybrid command in place. Only `with_app_command=False` takes it away from the
command, and then the bot still has it. If it is turned on again, the command gets a new one, which the bot doesn't have.
`CogUpdate.cfg` shows why a removal doesn't look for the present slash half: the registered one would then stay after
`remove_cog`. Every slash half links to its hybrid command instead. A slash command that somebody else registered under the
same name has no such link, so it stays.

Overlapping operations are refused, not queued. `ExtHangWait.cfg` and `CogHangWait.cfg` show why: with a queue, one hook
that never returns also blocks `close`, or anyone else who uses the name.

`reload_extension` calls `load_extension`, which subclasses may override. A context variable tells that call that the
name is reserved for it, even if the override awaits something first or uses a helper task.

A cancelled reload is not rolled back. `ExtHangRollback.cfg` shows why: whatever made the new `setup` hang can also hang the
old one. Then a time limit for the reload has no effect, and `asyncio.run` never returns. The original documentation promises a
roll-back "if an operation fails", which leaves this case open.

An unload empties the command groups of the extension, with and without the fixes. A use of a subcommand that is under way
remembers what was in them (`GroupUse.tla` in [command-concurrency](../command-concurrency/README.md)). The roll-back runs the old `setup` on the
same group objects. If `setup` itself calls `group.add_command`, the group has to be empty then, or the call raises
`CommandRegistrationError` and the extension is lost. `ExtGroupKept.cfg` shows this for a design that doesn't empty groups.
That includes subcommands that were renamed while the bot ran, which the group still has under the old name.

But `setup` doesn't bring back what decorators had added. So the roll-back remembers what was in each group, and after the
old `setup` it puts back what is missing:

- This includes nested groups, aliases, the slash half of hybrid groups, and subcommands from other extensions.
- If `setup` used the name of a subcommand for a new object, the new one stays, and the old one doesn't come back.
- If putting back raises, the roll-back has failed, and the extension is unloaded.

`can_run` goes through a copy of a list of checks, as `dispatch` does with the listeners. A check that is removed while a use
of a command is in its checks still runs for that use. `CogSkippedCheck.cfg` shows why it isn't skipped: a reload removes the
check of a cog and adds the one of the new version at the end of the list. A use that began before that would run neither.

A single command has checks of its own, and so has the autocomplete of a parameter. These lists have the same loop, with the same
copy. Cogs and extensions don't change them, so the model leaves them out. `tests/test_command_checks.py` removes, replaces and
adds a check at each moment of a use instead, for every kind of command.

## What users notice

- The bot has two lists of checks for all commands. Those of `check_once` and `bot_check_once` run first, and then those of
  `check` and `bot_check`. A use of a command runs all checks that a list had when the first one of that list began, also
  those that are removed meanwhile, for example with their cog. So a check can run after `cog_unload` of its cog was called.
  A check that is added meanwhile counts for the next use. But if a check of the second list is removed while the first list
  runs, then it doesn't run.
- The checks of a single command are a third list, and follow the same rule: what counts is the list when the first of them
  begins.
- A slash command that somebody else registered stays if a cog or hybrid command with the same name fails to load or is removed.
- A command that was renamed while it was registered, by `Command.update` or by setting `name`, is removed with its cog or
  extension. Before, it stayed under its old name. An overridden `remove_command` is called with each name that it is
  registered under.
- Finding the slash halves of hybrid commands takes one look through all slash commands of the bot, for each removed cog or
  extension and for each call of `remove_command`. In a bot with 50 slash commands in each of 2,000 guilds, removing a cog
  with 100 hybrid commands takes about 70 ms instead of less than 1 ms, and one `remove_command` about 40 ms.
- After an unload, `bot.help_command` is the one from before the extension, if `setup` has set the present one or its class was
  from the extension when it was set. After a reload that worked, it is the one that the new `setup` has set, or else the one from before.
- `remove_cog` removes all slash commands of a cog that has some for one guild and some for all guilds.
- The slash commands of a `GroupCog` can't be used or synced before its `cog_load` has returned, as those of other cogs. Discord
  tells a user who tries that the application did not respond. A `cog_load` that looks for the group in the command
  tree, or syncs the tree, doesn't find it there.
- If the name of the slash group of a `GroupCog` is taken, `add_cog` raises `CommandAlreadyRegistered` after `cog_load`, not
  before it, and then calls `cog_unload`. With `override=True` a `cog_load` that fails replaces nothing.
- A cog or hybrid command that can't be added leaves nothing behind. `cog_unload` is now also called if a slash command of the
  cog can't be added.
- A second operation on an extension that is being loaded, unloaded or reloaded raises `ExtensionAlreadyLoaded` (load)
  or `ExtensionNotLoaded` (unload, reload), with the message "Extension 'x' is still being loaded, unloaded or reloaded."
  If a hook never returns, the name stays refused until that task is cancelled.
- If a reload fails, then the old `setup` gets the old submodules when it imports them.
- A cancelled operation finishes the clean-up before it raises `CancelledError`, so it can end later than before. The
  cancellation ends the hook that is running. If another clean-up hook then hangs, the operation may never end, and a
  second cancellation is needed. That one also ends all hooks that are left, each where it first waits. `asyncio.wait_for`
  and `asyncio.run` cancel only once. See `ExtHangOneCancel.cfg`.
- If `teardown` unloads another extension in a task of its own and awaits that task, then the task counts its cancellations
  from zero. The first one that reaches it ends only one hook, so a third cancellation may be needed, and one more for each
  further task in between. An `await bot.unload_extension(...)` without a task doesn't have this limit.
- **Worse than in the original library:** a program whose unload has two hanging hooks doesn't end by itself. Take an extension
  with two cogs whose `cog_unload` never returns, and a `main()` that ends while `unload_extension` still runs. Originally
  `asyncio.run` returned after 0.4 seconds, and half of the extension was left. Now it doesn't return: `asyncio.run` cancels
  the unload once, which ends the first hook, and then waits for the second one. Ctrl+C ends it. `asyncio.wait_for` around
  `unload_extension`, `reload_extension` or `close` doesn't return either in this case. So a `cog_unload` or `teardown` that
  waits for something outside needs a time limit of its own.
- Python before 3.11 can't tell a cancellation from a hook that raises `CancelledError` by itself, for example by awaiting a
  task it cancelled. There, two such hooks also end the hooks that are left.
- If an overridden `remove_cog` or `remove_command` raises, the cog or command is removed nevertheless, and the unload
  finishes before it raises the error. A reload then rolls back.
- A cancelled load leaves nothing behind. A cancelled reload leaves the extension unloaded.
- If a reload fails and the old `setup` fails too, then nothing of the extension is left. The error of the old `setup` is raised.
- After a failed reload, the command groups of the old version have all their subcommands again.
- After a failed reload, the cooldowns and limits of the old version go on. A new version, or a cog that is added again
  later, starts without them. The cogs themselves are new objects, so what their attributes had collected is gone.
- After a failed load, the next one reads all files of the extension again. Modules that were imported before that load
  stay as they were.
- A `GroupCog` whose `cog_load` failed or was cancelled can be added again.
- `remove_cog` removes the slash group of a `GroupCog`, whatever its name is. A slash command that has the name of the cog
  stays.
- `add_cog` raises `ClientException` while a cog with the same name is being added, even with `override=True`.
- Unloading `p` no longer removes the cogs of `p.child` if that was loaded as an extension. If `setup` of `p` loads
  `p.child`, then `teardown` has to unload it. Without that, `p.child` keeps working after `p` is unloaded. Reloading such a
  `p` fails with `ExtensionAlreadyLoaded`, as before.
- An unload leaves alone a cog that another extension has put in the place of one of its own.
- `add_cog` raises `CancelledError` if it is cancelled in `cog_unload`, after a part of the cog couldn't be added. If
  `cog_unload` raises an error there, that is logged.
- `add_cog` and `remove_cog` refuse `guild` together with `guilds` before they change anything. `remove_cog` does so even if there is no cog with that name.

## Looked like bugs, but aren't

- An unload that is cancelled in `teardown` is still complete.
- `remove_cog` without the `guild` that `add_cog` got leaves the slash commands of that guild. The documentation says that
  it removes the global command then.
- `override=True` isn't undone if the new cog fails. The old cog is gone. The documentation promises no roll-back.

## Known limits

These stay with all fixes. "As before" means as in the original library.

- A help command that code of an extension sets after `setup`, for example in a command, counts as the main program's. It stays
  after the unload, as before, unless its class is from the extension.
- A task that `setup` has started counts as `setup` until the load ends. A help command that it sets before that goes with the
  extension.
- If the main program takes its help command out of a cog of an extension while the extension is reloaded, and that fails, then
  the help command is in the new cog afterwards.
- If `setup` sets the help command of another bot than the one that loads the extension, then that one stays, as before.
- A help command comes back without a name that another command has got meanwhile.
- A subclass of the bot that overrides `add_command` or the setter of `help_command` isn't called when a help command comes back.
  If a subclass has a `help_command` property of its own, which doesn't use that of the library, then no operation changes the
  help command.
- If the main program sets a help command with a class of the old version while a reload already loads the new one, then it goes
  with the new one. Both have the same module name.
- The help command of a cog can be used before `cog_load` has ended, if `__init__` has set it as `bot.help_command` and put
  it into the cog. Then `cog_check` and `cog_before_invoke` run for it, too. Set it in `cog_load` to avoid that.
- `close` doesn't stop a load or reload that is in progress. The extension can appear after `close` returned.
- A `cog_unload` that raises `CancelledError` by itself, by awaiting a task it cancelled, stops `close`. The bot is then
  not closed. A second `close` works. Python before 3.11 can't tell this from a real cancellation.
- The owner of a cog or command is found by the module that defines it. If `p` adds a cog from `p/part.py` and `p.part` is
  loaded as an extension too, then the cog counts as part of `p.part`. It stays when `p` is unloaded, and `p` can't be loaded
  again before `p.part` is unloaded.
- A `tasks.loop` at module level can break the roll-back. If `teardown` cancels it and the new file fails at once, the old
  `setup` starts the loop before it could end. That raises `RuntimeError`, and the extension is lost. Loops in cogs are fine.
- The roll-back runs `setup` a second time on the same objects. If `setup` looks up a subcommand that a decorator added, for
  example with `group.get_command`, it finds an empty group. If it fills a module-level `app_commands.Group`, the commands are
  still in there and `add_command` raises. In both cases the extension is lost after a failed reload, as before.
- A subcommand that an extension adds to a group of another extension stays when the first one is unloaded, as before. Loading
  it again then fails, unless `teardown` removes the subcommand.
- A roll-back also puts back such a subcommand if its own extension was unloaded or reloaded while the failing reload waited
  for a hook. The subcommand then runs the code of the unloaded version.
- A hybrid group removes a subcommand from its slash half by name, as before. `remove_command` of the group with an alias also
  removes a slash-only subcommand that has the name of the alias.
- A roll-back brings back the old version of one extension. If its `setup` loads others, such as `p.child`, these come from
  their present files, so parent and child can have different versions after it. If the files of the child are broken too, the
  roll-back fails, and both are unloaded, as before. Keeping only the old submodules of the child is no solution: its main
  file would be the new one, which may not fit them.
- A nested extension that stays loaded while its parent is unloaded runs the parent's file again when it imports from it.
- If someone else calls `add_cog` with a cog of an extension while that extension unloads, the cog can stay.
- If `setup` starts `add_cog` in a task of its own and fails, that task goes on after the clean-up.
- If someone else calls `add_cog` during a roll-back, with a cog of the same class and name as an old one, then that cog also
  gets the old limits.
- The limits of a cog start again after a failed reload if `setup` makes a new class or another name for it each time. So do
  those of commands that share one function, if `__init__` leaves out some of them.
- A slash command that `override=True` replaced doesn't come back if a later slash command of the new cog can't be added.
- While a cog with a check for all commands is reloaded, there is a time without that check: from the removal of the old cog to
  the end of `cog_load` of the new one. A command that is used then doesn't run it, as before.

## Configs

"Error" is the expected result where a property is named. Times are TLC's own with 4 workers, while
other programs kept the computer busy.

| Config | Expected | Distinct states | Time |
|---|---|---|---|
| `CogHang` | no error | 181,181 | 37 s |
| `CogMoreFaults` | no error | 234,844 | 165 s |
| `CogRegistration` | no error | 181,181 | 158 s |
| `ExtHangSetup` | no error | 124,858 | 270 s |
| `ExtHang` | no error | 124,858 | 196 s |
| `ExtThreeTasks` | no error | 191,694 | 145 s |
| `ExtWait` | no error | 63,866 | 46 s |
| `ExtensionLifecycle` | no error | 190,824 | 115 s |
| `ExtOthers` | no error | 1,061,999 | 119 s |
| `ExtUses` | no error | 25,485 | 8 s |
| `CogUses` | no error | 255,591 | 57 s |
| `ExtHelp` | no error | 259,782 | 54 s |
| `ExtHelpOff` | no error | 259,782 | 55 s |
| `ExtHelpShared` | no error | 210,195 | 55 s |
| `CogAddCogRace` | `AllOrNothing` | 50,683 | 36 s |
| `CogAsWritten` | `AllOrNothing` | 6,957 | 10 s |
| `CogEarlyGroup` | `OnlyLoadedCogs` | 3,504 | 11 s |
| `CogEarlyGroupHooks` | `UseHooksPaired` | 28,576 | 4 s |
| `CogGroupLeak` | `AllOrNothing` | 6,949 | 17 s |
| `CogGroupNotRemoved` | `AllOrNothing` | 23,072 | 15 s |
| `CogHangWait` | `EveryoneFinishes` | 12,488 | 10 s |
| `CogHooksPaired` | `HooksPaired` | 10,190 | 12 s |
| `CogInjectNoUndo` | `AllOrNothing` | 10,172 | 13 s |
| `CogLiveChecks` | `RegisteredChecksRun` | 135,290 | 6 s |
| `CogRemoveByName` | `OthersUntouched` | 13,416 | 30 s |
| `CogSkippedCheck` | `RemovedChecksRun` | 134,768 | 10 s |
| `CogStickyGuild` | `AllOrNothing` | 23,354 | 11 s |
| `CogSuccessLasts` | `SuccessLasts` | 50,683 | 18 s |
| `CogSwallowedCancel` | `CancelIsRaised` | 22,897 | 33 s |
| `CogUpdate` | `AllOrNothing` | 54,043 | 46 s |
| `ExtAsWritten` | `AllOrNothing` | 413 | 3 s |
| `ExtCancelIsRaised` | `CancelIsRaised` | 2,937 | 4 s |
| `ExtCancelLoad` | `AllOrNothing` | 1,380 | 3 s |
| `ExtCancelUnload` | `AllOrNothing` | 1,481 | 4 s |
| `ExtGroupEmptied` | `GroupsIntact` | 12,878 | 5 s |
| `ExtGroupKept` | `LastSuccessWins` | 7,231 | 5 s |
| `ExtHelpHeld` | `LastHelpAtRest` | 49,333 | 7 s |
| `ExtHelpLost` | `LastHelpAtRest` | 2,967 | 3 s |
| `ExtHelpSnapshot` | `LastHelpAtRest` | 3,003 | 3 s |
| `ExtHelpStays` | `LastHelpAtRest` | 2,959 | 2 s |
| `ExtHangFinish` | `SecondCancelEnds` | 22,871 | 5 s |
| `ExtHangOneCancel` | `CancelEnds` | 13,878 | 6 s |
| `ExtHangRollback` | `CancelEnds` | 16,139 | 7 s |
| `ExtHangWait` | `EveryoneFinishes` | 36,553 | 6 s |
| `ExtLastSuccessWins` | `LastSuccessWins` | 14,792 | 6 s |
| `ExtNestedStrip` | `AllOrNothing` | 3,233 | 4 s |
| `ExtOverlap` | `OwnCode` | 1,376 | 4 s |
| `ExtRenamedKept` | `LastSuccessWins` | 19,712 | 7 s |
| `ExtRollbackLimits` | `LimitRespected` | 3,216 | 5 s |
| `ExtRollbackNames` | `RemovedForGood` | 32,437 | 7 s |
| `ExtRollbackNewCode` | `OwnCode` | 3,411 | 4 s |
| `ExtRollbackRemnants` | `AllOrNothing` | 6,861 | 4 s |
| `ExtStaleSnapshot` | `AllOrNothing` | 22,294 | 7 s |
| `ExtSubmodulesKept` | `AllOrNothing` | 413 | 3 s |

The numbers of the runs without an error are exact. TLC stops at the first error, so for all others the number varies a
little from run to run, and a lot for those that stop at `EveryoneFinishes`, `CancelEnds` or `SecondCancelEnds`.

`ExtHang` and `ExtHangSetup` show the fixes: a second cancellation always ends an operation, and one is enough if only
`setup` and `cog_load` hang. `ExtHangOneCancel`, `ExtHangRollback` and `ExtHangFinish` show the limit and two designs that
were rejected. `ExtGroupKept` shows a third one: there a reload whose new version fails loses the extension, although no hook
fails in the roll-back. `CogUpdate` shows a fourth one: there the slash half of a hybrid command outlives its cog, if it was
turned off before. `CogSkippedCheck` shows a fifth one: there a use runs neither the old nor the new version of a check.

A use of a command changes nothing that others read, so one use stands for any number of them.

In `ExtHelp`, `ExtHelpStays`, `ExtHelpLost`, `ExtHelpShared` and `ExtHelpHeld`, the `setup` of two extensions sets the help
command, and the main program has set one before. In the last two, the second extension takes a class of the first one for it if
that is there. In `ExtHelpOff` and `ExtHelpSnapshot`, `setup` of the second one sets it to `None`. In the others, no `setup`
does either, and their `Fixed` doesn't name the four bugs of the help command. `HelpLost`, `HelpSnapshot` and `HelpHeld` aren't
bugs of the original library, where the help command of the extension stayed. They are what simpler fixes of `HelpStays` would
do.

Each task does one operation. No bug in the table needs more than two that overlap. More were compared: three tasks on one
extension (`ExtThreeTasks`), and in the cog model three tasks with two faults and two cancellations (`CogMoreFaults`).
Every step of the extension model is taken in `ExtensionLifecycle`, except `StopWaiting`. That one exists only with
`Design = "wait"`, and `ExtWait` takes it. This was checked with a message on the first use of each step, since `-coverage 1`
needs more than 2.5 GB of memory for this model.


## Commands

From this folder, with `tla2tools.jar` from the TLA+ project:

```
java -cp tla2tools.jar tlc2.TLC -workers 2 -config CogRegistration.cfg CogRegistration.tla
java -cp tla2tools.jar tlc2.TLC -workers 2 -config ExtensionLifecycle.cfg ExtensionLifecycle.tla
```

`Cog*.cfg` belong to `CogRegistration.tla`, the others to `ExtensionLifecycle.tla`.

From the root of the repository, with the library installed. No network is used:

```
python -m pytest tests/test_ext_commands_cog_registration.py
python -m pytest tests/test_command_checks.py
python -m pytest tests/test_ext_commands_extensions.py
python -m pytest tests/test_ext_commands_help_orders.py
python -m pytest tests/test_ext_commands_extensions_end_to_end.py
```

These are the tests of single cogs and commands, of the checks of single commands, of extensions, and of a real bot that is
connected to a fake Discord on 127.0.0.1.

## Not checked by TLC

The tests cover these parts, which TLC doesn't:

- That the models match the Python code. For uses of commands, `test_use_of_a_command_in_every_order_with_changes_of_cogs`
  takes the library through every order of one use and two changes of cogs.
- Hooks that call back into the bot, for example a `setup` that loads another extension, overridden methods, and garbage
  collection.
- Cancellations that the caller of an operation caught before. `Task.cancelling()` still counts them. The models count only
  those during the operation.
- Modules that were imported before their extension was loaded. A failed load puts them back. The model has none, so there the
  fix only removes submodules.
- That the bot has two lists of checks for all commands. The model has one, which stands for each of them alone. What
  happens to the second list while the first one runs is in
  `test_each_list_of_checks_counts_from_its_first_check`.
- `GuildArguments`, and the checks of single commands.
- Cooldowns after a failed reload, and the limits of the help command. `LimitRespected` is only about uses of a command in a
  cog at the same time.
- The parts of a command group: nesting, aliases, slash halves, names that are used twice, and subcommands that belong to
  another extension, except when that extension is unloaded meanwhile (see "Known limits").
- Other effects of `Command.update`: new names and aliases, and guild commands. They have a model of their own,
  [command-update](../command-update/README.md).

Nothing checks these:

- Hooks that ignore a cancellation.
- Context menus except for their checks, message commands with several aliases, the help command of a cog before its `cog_load`, and other threads. The bot isn't thread-safe.
- That each fix works without the others. The models fix all bugs but one, or none. The tests ran after each fix, in the order
  in which they were made.
