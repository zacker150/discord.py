# Notes: work in progress (paused 2026-12-29)

The model runs, but it stops at its initial state because of a mistake in the model (see "Not confirmed").
Nothing about the library is checked by the model so far.

## Done
- `repro/repro_lifecycle.py`: reproductions against the real library. Each asserts the correct behavior, so it
  fails until its bug is fixed.
- `ExtensionLifecycle.tla`: the PlusCal model and its translation, with 16 bug names in `Fixed`.
- `gen.py`: temporary; writes all `.cfg` files. `run.sh`: temporary; runs several configs. Its scratchpad path is
  hard-coded. Remove both before the final commit.
- `README.md`: only the introduction, the promises and "What is modeled".

## Confirmed by a run
- Baseline: all 416 existing tests pass (122 + 63 + 231, run in three parts).
- Reproductions: the last full run gave 24 failures, one or more for each of the 16 bugs, and 3 passing controls.
  I read every failure reason. After that run only the order of assertions changed, in four tests (three `Overlap`,
  one `RollbackImportsNewCode`). Those four were rerun and fail on damaged state, not only on the error type.
- PlusCal translation succeeds (pcal.trans).

## Bugs reproduced
Names are those in `Fixed`. "Tests" are in the reproduction file.

| Name | Effect | Where | Smallest fix |
|---|---|---|---|
| CancelLoad | A cancelled load leaves cogs, listeners and the module behind | bot.py `_load_from_module_spec` | Clean up on `CancelledError` too, and finish the clean-up |
| CancelUnload | A cancelled unload leaves half the extension | bot.py `_remove_module_references`, `unload_extension` | Remember the cancellation, finish, then raise it |
| CancelReload | A cancelled reload does not bring the old extension back | bot.py `reload_extension` | Roll back on `CancelledError` too |
| SwallowedCancel | A cancellation during the undo's `cog_unload` is lost | cog.py `_inject` (`finally: raise e`) | Let `CancelledError` through |
| RollbackRemnants | If the old `setup` fails in the rollback, its cogs stay with no extension | bot.py `reload_extension` | Clean up after a failed rollback |
| RollbackNewCode | The old `setup` imports the new, broken submodule | bot.py `reload_extension` | Restore `sys.modules` before calling `lib.setup` |
| SubmodulesKept | After a failed import, stale submodules are used by the next load | bot.py `_load_from_module_spec` | Remove submodules too |
| Overlap | Overlapping operations on one extension wipe or revert a successful one | bot.py load, unload, reload | Reject an operation on a name that is busy |
| AddCogRace | Two `add_cog` calls with one name both succeed; one can never be removed | bot.py `add_cog` | Reserve the name until `add_cog` ends |
| StaleSnapshot | An unload removes another extension's cog that took over the name | bot.py `_remove_module_references` | Check that the cog is still the same object |
| NestedStrip | Unloading `p` strips the separately loaded `p.child`, which stays listed | bot.py `_remove_module_references`, `_call_module_finalizers` | Skip modules that belong to another loaded extension |
| GroupLeak | A failing `cog_load` leaves the `GroupCog`'s slash group | bot.py `add_cog` | Remove the group on failure |
| GroupNotRemoved | `remove_cog` looks up the slash group by cog name, ignores its guilds, and can delete another command | bot.py `remove_cog` | Remove the group object by its own name and guilds |
| InjectNoUndo | A duplicate slash command leaves commands, listeners and the bot-wide check | cog.py `_inject` | Undo everything and call `cog_unload` |
| RemoveByName | Cleaning up a hybrid command deletes someone else's slash command of the same name | bot.py `remove_command` | Remove it only if it is the same object |
| StickyGuild | After a guild command, global commands of the cog are not removed | cog.py `_eject` (`guild_ids = guild_ids or ...`) | Use a separate variable per command |

Test names match the bug names, except: RollbackRemnants is `test_RollbackLeavesRemnants`, RollbackNewCode is
`test_RollbackImportsNewCode`, SubmodulesKept is `test_FailedLoadKeepsSubmodules`, Overlap is
`test_OverlapSameName_*`, NestedStrip is `test_NestedExtension`. `test_HybridUndo` belongs to InjectNoUndo.

## Not confirmed
- `Small.cfg` and `ExtensionLifecycle.cfg` (all bugs fixed) both report: `AllOrNothing` is violated by the initial
  state. This is a model mistake, not a library bug. The initial state has extension `A` loaded and also gives the
  main program the slash command `hyb`, so `A` misses its own. `AsWritten.cfg` never got a slot. No state counts yet.
- The smallest fixes are designs. No fix was tried on library code.
- That each `Without<Bug>.cfg` fails, and with which property.

## Next steps
0. In the `variables` section, allow a foreign slash command only if neither `A` nor `B` is loaded:
   `foreign \in IF loaded \cap {"A", "B"} = {} THEN InitForeign ELSE {"no"}`. Translate again with `pcal.trans
   -nocfg`. It writes an `.old` file, and TLC writes `*_TTrace_*` files: don't commit them.
1. Run `Small.cfg` (one task), then `ExtensionLifecycle.cfg`. Fix the model or shrink the bounds as needed.
2. Run `AsWritten.cfg` and the 16 `Without*.cfg`. Record the property each violates. Where one bug masks another,
   leave out both fixes.
3. Add a config with `Hang = 1` for `Design = "reject"` (others must finish) and `"wait"` (must fail). It shows why
   overlapping operations are rejected, not queued: `close()` would wait forever for a stuck `setup`.
4. Run `-coverage 1`; compare bounds (three tasks, two faults, two cancellations).
5. Finish the README: properties, bugs, configs with state counts, commands, assumptions, what is left out, and
   "Looked like bugs, but aren't" (a cancelled `teardown` still unloads; `remove_cog` without the `guild` that
   `add_cog` got; `override=True` is not undone when the new cog fails).
6. Delete `gen.py`, `run.sh`, `Small.cfg` and this file.
