# Extension and cog lifecycle

An *extension* is a Python file that adds features to a running bot. A *cog* is a class inside it that
groups commands and event listeners. The bot can load, unload and hot-reload extensions while it runs.
This folder checks that machinery with TLA+ and its model checker TLC, which tries every order of events.

Code covered:

- `discord/ext/commands/bot.py`: `load_extension`, `unload_extension`, `reload_extension`,
  `_load_from_module_spec`, `_remove_module_references`, `_call_module_finalizers`, `add_cog`, `remove_cog`.
- `discord/ext/commands/cog.py`: `Cog._inject`, `Cog._eject`, and the hooks `cog_load` and `cog_unload`.
- `discord/app_commands/tree.py`: `add_command`, `remove_command`, `_remove_with_module`.

## What is promised

- `reload_extension`: "if an operation fails mid-reload then the bot will roll-back to the prior working state".
- `extensions.rst`: after a failed reload "the bot will pretend as if the reload never happened".
- `unload_extension`: "all commands, listeners, and cogs are removed from the bot and the module is un-imported".
- `add_cog`: raises `ClientException` when "a cog with the same name is already loaded".
- `remove_cog`: "All registered commands and event listeners that the cog has registered will be removed as well".

## Result

The current code has 16 bugs. All were reproduced with the real library. Four mechanisms fix them, in `fixes.patch`.
The patch is a prototype against commit 6a4a72e4. It is not applied on this branch.

## What is modeled

Two models, because one with every detail is too large to read. In both, one event loop thread runs all tasks. A task
gives it up only when a *hook* suspends. A hook is code of the bot's author: `setup`, `teardown`, `cog_load` or
`cog_unload`. So one step of a model is what Python runs from the end of one hook to the start of the next. A hook may
return, raise, or be cancelled. `cog_unload` and `teardown` may raise too, but the library ignores that, so it equals
returning.

- `CogRegistration.tla`: `add_cog` and `remove_cog` for single cogs. It has every part of a cog: text command, hybrid
  command, slash commands (global, for one guild, and the group of a `GroupCog`), listener and bot-wide check. The main
  program may own a slash command with a clashing name. It leaves out extensions and modules.
- `ExtensionLifecycle.tla`: load, unload, reload and `close`, with `bot.extensions`, `sys.modules` and one submodule per
  extension. A cog is only "registered" or "not registered". Extension `A` has two cogs. `B` replaces one of them with
  `override=True`. `N` is nested: its module is a submodule of `A`. It leaves out the parts of a cog, and `add_cog` and
  `remove_cog` calls from outside an extension, except those of `close`.

The constant `Fixed` lists the bugs that count as fixed. With an empty set the models describe the current code.

## Properties

| Property | Model | Meaning |
|---|---|---|
| `AllOrNothing` | both | A cog, or an extension, that nobody works on is there completely or gone completely |
| `SuccessLasts` | Cog | After a successful `add_cog` the cog stays until somebody removes it |
| `HooksPaired` | Cog | A cog whose `cog_load` finished gets `cog_unload` when it isn't registered any more |
| `OthersUntouched` | Cog | The main program's slash command survives, unless `override=True` replaced it |
| `LastSuccessWins` | Ext | An extension is what the last successful operation left. A failure changes nothing |
| `OwnCode` | Ext | A module and its `setup` use the submodule of their own version |
| `CancelIsRaised` | both | A task that was cancelled ends as cancelled |
| `EveryoneFinishes` | both | Every operation ends, even if a hook of another task never returns |

`EveryoneFinishes` is the liveness property. It assumes that a started task gets to run, and that every hook ends in the
end, except those of the task named by `Hang`. That task has no promise, and neither does anything it calls.

## Bugs

Lines are those of commit 6a4a72e4. "Config" fixes every bug except this one. Test names are in `repro/repro_lifecycle.py`.

| Name | What goes wrong | Trigger | Where | Severity | Violates | Config |
|---|---|---|---|---|---|---|
| `Overlap` | A successful load is wiped, or a successful reload is reverted to the old version | Two operations on one extension overlap, for example `!reload` typed twice | `bot.py` 956, 1041, 1088 | high | `OwnCode`, `LastSuccessWins` | `ExtOverlap` |
| `RollbackNewCode` | The roll-back runs the old `setup` with the new, broken submodule. The extension is lost | A failed reload, if `setup` itself imports a submodule | `bot.py` 1148-1152 | high | `OwnCode` | `ExtRollbackNewCode` |
| `CancelReload` | The extension is gone or half there. No roll-back | A reload is cancelled, for example by a timeout | `bot.py` 1144 | high | `LastSuccessWins` | `ExtCancelReload` |
| `InjectNoUndo` | Commands, listeners and the bot-wide check of a failed cog stay. The check can block every command | A slash command of the cog has a name that is taken | `cog.py` 709-751, `bot.py` 262 | high | `AllOrNothing`, `HooksPaired` | `CogInjectNoUndo` |
| `RemoveByName` | Cleaning up a hybrid command deletes a slash command of another cog | A hybrid command fails to load because its name or alias is taken | `bot.py` 273-287 | high | `OthersUntouched` | `CogRemoveByName` |
| `GroupNotRemoved` | `remove_cog` looks for the slash group under the cog's name. The group stays, and a command with the cog's name is deleted | The group's name differs from the cog's, which is the default, or the group is for a guild | `bot.py` 892-898 | medium | `AllOrNothing` | `CogGroupNotRemoved` |
| `CancelLoad` | Cogs, listeners and the module stay, but the extension isn't listed | A load is cancelled | `bot.py` 974 | medium | `AllOrNothing` | `ExtCancelLoad` |
| `CancelUnload` | Half of the extension stays | An unload is cancelled during `cog_unload` | `bot.py` 911, 1041 | medium | `AllOrNothing` | `ExtCancelUnload` |
| `AddCogRace` | Both calls succeed. Listeners and checks of the first cog can never be removed | Two `add_cog` calls with one name overlap, and the cogs have no commands | `bot.py` 797-810 | medium | `AllOrNothing`, `SuccessLasts` | `CogAddCogRace` |
| `RollbackRemnants` | Cogs of the old version stay, but the extension isn't listed | The old `setup` fails in the roll-back | `bot.py` 1148 | medium | `AllOrNothing` | `ExtRollbackRemnants` |
| `SubmodulesKept` | The next load uses an old submodule, even after the file was corrected | The extension's module raises while it is imported | `bot.py` 962-970 | medium | `AllOrNothing` | `ExtSubmodulesKept` |
| `NestedStrip` | `p.child` loses its cogs but is still listed as loaded | `p` is unloaded or reloaded while `p.child` is loaded as an extension | `bot.py` 911-954 | medium | `AllOrNothing` | `ExtNestedStrip` |
| `GroupLeak` | The slash group of a `GroupCog` stays, so adding the cog again fails | `cog_load` raises or is cancelled | `bot.py` 806-809 | medium | `AllOrNothing` | `CogGroupLeak` |
| `StickyGuild` | A global slash command stays after `remove_cog` | The cog has a guild slash command before it | `cog.py` 763 | medium | `AllOrNothing` | `CogStickyGuild` |
| `StaleSnapshot` | An unload removes a cog of another extension | While `A` unloads, `B` replaces one of `A`'s cogs | `bot.py` 914-916 | low | `AllOrNothing` | `ExtStaleSnapshot` |
| `SwallowedCancel` | The task goes on as if it wasn't cancelled | Cancelled in `cog_unload` after a failed `add_cog` | `cog.py` 726-729 | low | `CancelIsRaised` | `CogSwallowedCancel` |

## Fixes

| Mechanism | What it does | Fixes |
|---|---|---|
| One undo for a cog | `Cog._inject` and `Cog._eject` share one function that removes what the cog added, by object and not by name. A hybrid command that fails to register removes its own text half | `GroupLeak`, `GroupNotRemoved`, `InjectNoUndo`, `RemoveByName`, `StickyGuild`, `SwallowedCancel` |
| Clean-up runs to the end | Each step runs even if the one before it failed or was cancelled. Then the cancellation is raised, or else the first error. If the old `setup` fails in a roll-back, its error is raised | `CancelLoad`, `CancelUnload`, `CancelReload`, `RollbackRemnants` |
| Names have an owner | A name that is being worked on is refused to others. A module belongs to the nearest extension that contains it. A cog is removed only if it still has the name | `Overlap`, `AddCogRace`, `StaleSnapshot`, `NestedStrip` |
| Modules are saved and put back | A failed load or reload restores `sys.modules`, and a roll-back does so before the old `setup` runs | `RollbackNewCode`, `SubmodulesKept` |

Overlapping operations are refused, not queued. `ExtHangWait.cfg` and `CogHangWait.cfg` show why: with a queue, one hook
that never returns also blocks `close`, or anyone else who uses the name.

`reload_extension` calls `load_extension`, which subclasses may override. A context variable tells that call that the
name is reserved for it, even if the override awaits something first or uses a helper task.

Checked with the patch on a full checkout, with Python 3.14 on Windows:

- All 416 existing tests pass. All 28 tests of `repro_lifecycle.py` pass; without the patch 25 of them fail.
- All 28 tests of `after_fixes.py` pass. They try user code that calls back into the bot, overridden bot methods, sync
  hooks, a second cancellation during clean-up, a stuck operation during `close`, and garbage collection.
- pyright 1.1.394 reports the same 0 errors and 19 warnings as before. `ruff format --check` (0.12) reports nothing.
- It also applies on top of `specs/command-concurrency/fixes.patch` (commit 75802a88). Both change `cog.py`, but not the
  same lines: that patch changes `Cog.__new__`, this one the imports and `_inject` to `_eject`. With both, all tests
  above and that patch's own scripts pass.

### What users notice

- A second operation on an extension that is being loaded, unloaded or reloaded raises `ExtensionAlreadyLoaded` (load)
  or `ExtensionNotLoaded` (unload, reload). If a hook never returns, the name stays refused until that task is cancelled.
- `add_cog` raises `ClientException` while a cog with the same name is being added, even with `override=True`.
- Unloading `p` no longer removes the cogs of `p.child` if that was loaded as an extension. If `setup` of `p` loads
  `p.child`, then `teardown` has to unload it. Without that, `p.child` now keeps working after `p` is unloaded.
  Reloading such a `p` fails with `ExtensionAlreadyLoaded`, as it does today.
- A cancelled unload finishes the clean-up first, and a cancelled reload runs the old `setup` again. So they end later
  than today. Another cancellation interrupts the hook that is running, never the clean-up itself.
- `cog_unload` is now also called if a slash command of the cog can't be added. If it raises then, that is logged.
- If an overridden `remove_cog` raises, the unload finishes before it raises the error.

## Looked like bugs, but aren't

`repro/not_bugs.py` shows these with the library.

- An unload that is cancelled in `teardown` is still complete.
- `remove_cog` without the `guild` that `add_cog` got leaves the slash commands of that guild. The documentation says that
  it removes the global command then.
- `override=True` isn't undone if the new cog fails. The old cog is gone. The documentation promises no roll-back.

## Known limits

- `close` doesn't stop a load or reload that is in progress. The extension can appear after `close` returned.
- A `cog_unload` that raises `CancelledError` by itself, by awaiting a task it cancelled, stops `close`. The bot is then
  not closed. A second `close` works. Python before 3.11 can't tell this from a real cancellation.
- If someone else calls `add_cog` with a cog of an extension while that extension unloads, the cog can stay.
- If `setup` starts `add_cog` in a task of its own and fails, that task goes on after the clean-up.
- A slash command that `override=True` replaced doesn't come back if the new cog fails to load.

## Configs

"Error" is the expected result where a property is named. Times are TLC's own, with 2 workers.

| Config | Expected | Distinct states | Time |
|---|---|---|---|
| `CogHang` | no error | 121,670 | 13 s |
| `CogMoreFaults` | no error | 161,301 | 30 s |
| `CogRegistration` | no error | 121,670 | 24 s |
| `ExtHang` | no error | 72,000 | 8 s |
| `ExtThreeTasks` | no error | 276,294 | 1 min |
| `ExtWait` | no error | 68,444 | 24 s |
| `ExtensionLifecycle` | no error | 245,670 | 1 min |
| `CogAddCogRace` | `AllOrNothing` | 40,478 | 7 s |
| `CogAsWritten` | `AllOrNothing` | 5,571 | 3 s |
| `CogGroupLeak` | `AllOrNothing` | 5,548 | 3 s |
| `CogGroupNotRemoved` | `AllOrNothing` | 18,824 | 4 s |
| `CogHangWait` | `EveryoneFinishes` | 23,920 | 4 s |
| `CogHooksPaired` | `HooksPaired` | 11,977 | 3 s |
| `CogInjectNoUndo` | `AllOrNothing` | 12,033 | 3 s |
| `CogRemoveByName` | `OthersUntouched` | 8,822 | 3 s |
| `CogStickyGuild` | `AllOrNothing` | 18,793 | 5 s |
| `CogSuccessLasts` | `SuccessLasts` | 40,478 | 8 s |
| `CogSwallowedCancel` | `CancelIsRaised` | 18,447 | 4 s |
| `ExtAsWritten` | `AllOrNothing` | 406 | 2 s |
| `ExtCancelIsRaised` | `CancelIsRaised` | 2,922 | 2 s |
| `ExtCancelLoad` | `AllOrNothing` | 1,370 | 2 s |
| `ExtCancelReload` | `LastSuccessWins` | 3,261 | 3 s |
| `ExtCancelUnload` | `AllOrNothing` | 1,453 | 2 s |
| `ExtHangWait` | `EveryoneFinishes` | 35,369 | 4 s |
| `ExtLastSuccessWins` | `LastSuccessWins` | 14,375 | 4 s |
| `ExtNestedStrip` | `AllOrNothing` | 3,140 | 2 s |
| `ExtOverlap` | `OwnCode` | 1,368 | 2 s |
| `ExtRollbackNewCode` | `OwnCode` | 3,260 | 3 s |
| `ExtRollbackRemnants` | `AllOrNothing` | 6,733 | 3 s |
| `ExtStaleSnapshot` | `AllOrNothing` | 22,997 | 6 s |
| `ExtSubmodulesKept` | `AllOrNothing` | 406 | 2 s |

For runs that stop at an error, the number of states varies a little from run to run.

Each task does one operation. No bug in the table needs more than two that overlap. More were compared: three tasks on one
extension (`ExtThreeTasks`), and in the cog model three tasks with two faults and two cancellations (`CogMoreFaults`).
`-coverage 1` shows that every step is taken in the main configs, except `StopWaiting`. That one exists only with
`Design = "wait"`, and `ExtWait` takes it.

## Commands

From this folder, with `tla2tools.jar` from the TLA+ project:

```
java -cp tla2tools.jar tlc2.TLC -workers 2 -config CogRegistration.cfg CogRegistration.tla
java -cp tla2tools.jar tlc2.TLC -workers 2 -config ExtensionLifecycle.cfg ExtensionLifecycle.tla
```

`Cog*.cfg` belong to `CogRegistration.tla`, the others to `ExtensionLifecycle.tla`. From the root of the repository, with
the library installed; no network is used:

```
python -m pytest specs/extension-lifecycle/repro/repro_lifecycle.py   # fails for each bug that is not fixed
python -m pytest specs/extension-lifecycle/repro/not_bugs.py          # passes with and without the patch
git apply specs/extension-lifecycle/fixes.patch                       # in a copy of the repository
python -m pytest specs/extension-lifecycle/repro/after_fixes.py       # passes with the patch
```

## Not checked by TLC

- That the models match the Python code. The bug scripts and `after_fixes.py` test that at the places they cover.
- Hooks that call back into the bot, overridden methods, and garbage collection. `after_fixes.py` tests them.
- Modules that were imported before their extension was loaded. The patch puts them back after a failed load. The model
  has none, so there the fix only removes submodules.
- Context menus, message commands with several aliases, the help command, and other threads. The bot isn't thread-safe.
- That each fix works without the others. The models fix all bugs but one, or none.
