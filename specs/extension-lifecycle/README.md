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

## What is modeled

- The registries: `bot.extensions`, `sys.modules` (each extension and one submodule), `bot.cogs`, text commands,
  listeners, bot-wide checks and the slash command tree.
- Extension `A` with two cogs: `g`, a `GroupCog`, and `k`, with a hybrid command, a guild slash command, a global
  slash command, a listener and a bot-wide check. Extension `B` replaces cog `k` with `override=True`. Extension
  `N` is nested: its module is a submodule of `A`. Its cog `n` has only a listener and a check.
- Tasks that each load, unload or reload an extension, or call `add_cog` or `remove_cog` directly.
- A slash command that the main program registered and that may collide with cog `k`.
- User hooks (`setup`, `teardown`, `cog_load`, `cog_unload`). Each one suspends. It then returns, raises, or is
  cancelled. `cog_unload` and `teardown` may raise too, but the library ignores that, so it equals returning.
- A final step called the probe: when all tasks are done, it unloads everything, removes all cogs and loads `A`.

One event loop thread runs everything. The variable `loop` names the task that has it. Other tasks get in only when
that task suspends at an `await`, exactly as in asyncio.
