# Command.update

`Command.update(**kwargs)` changes a command while the bot runs, for example its help text. It does that by running
`__init__` on the same object again, with the arguments that the command was created with and the new ones on top.
Everything else that a command has, `update` has to put back by hand: what decorators and methods have set later, its
subcommands, its group, and the slash command that the bot already has. What it forgets is lost.

This folder has a TLA+ model of that. TLC, the model checker, tries all calls in every order and checks what users can see.

## Terms

- *Group*: a command with subcommands, like `!tag add` and `!tag remove`.
- *Slash command*: a command that people pick from Discord's menu. The bot sends Discord a list of them, which is called
  *sync*.
- *Hybrid* command or group: a text command and a slash command in one object. The slash part is `app_command`, here called
  the *slash half*.
- *Fallback*: Discord can't run a slash group itself. So a hybrid group can offer its own function as one more slash
  subcommand.
- *GroupCog*: a class with commands. As slash commands, they are all subcommands of one group, which the class makes.

## What is modeled

One command, and maybe another one that has a name which the first would like to have. The command is a text command, a group,
a hybrid command or a hybrid group. It gets added to a bot, to a group, or with a GroupCog, where it can be in
a hybrid group, and removed and added again. In between, in any order and any number of times:

- `update` with every combination of the arguments that a config has: name, description, alias, fallback, guilds (the
  servers that have the slash command), slash command on or off, and one *setting*
- `update` with a wrong argument, which raises an error. "Early" is an error in `Command.__init__`, "late" is one while the
  slash half is made. A fallback with the name of a subcommand is a third kind.
- a setting is changed by a decorator above `@command` or by a method. A setting is the checks, the hooks, the limit
  (`max_concurrency`) or `enabled`. It can also come from a decorator below `@command` or from an argument
- a subcommand is added or removed
- the command is used, as a text or as a slash command

**Interleavings.** `update` and all other calls above are synchronous, so nothing can happen in the middle of one. The model
takes each as one step. Only a use of the command takes time: it waits for its checks and for its callback. Any call can come
while it waits, also from the command itself. So a use has three steps: it starts and its checks run, it reads its arguments
and the before hook runs, the callback ends and the after hook runs. One use at a time is enough, since uses don't share
anything here. The limits, which they do share, are in `specs/command-concurrency`.

**Settings.** `update` treats each setting on its own. So a run of the model has only one of them.

The model keeps the slash command that sync would send (`sent`) apart from the one that the command object has (`c.half`),
and knows whether they are the same object (`same`). Most of the bugs are that they are not.

`Fixed` in a config is the set of bugs that are fixed. `Accepted` is the set of known limits that the properties overlook.

## Properties

| Property | Meaning |
|---|---|
| `NothingLost` | The command has what the user has set last, wherever that was set. `update` changes only what it is given |
| `KnowsItsGroup` | A command in a group knows its group, and so its full name |
| `TextAndSlashAgree` | A hybrid group has the same subcommands as text and as slash commands |
| `DiscordGetsIt` | The next sync sends the current description and the current subcommands |
| `KnownAsAdded` | The bot knows the command by the name, alias and guilds that it had when it was added. New ones wait until it is added again |
| `RemovesItsNames` | Removing the command takes away all of its names. Removing an alias takes away only that |
| `OthersUntouched` | Another command keeps its name |
| `RefusedChangesNothing` | If `update` raises an error, the command stays as it was |
| `AfterHookRuns` | If the before hook of a use ran, then its after hook runs too |
| `SlashUseHasArguments` | A slash use gets its arguments |
| `SlashUseHasCog` | A slash use of a hybrid command in a GroupCog runs with the cog, and asks the checks of the cog |

A decorator below `@command` beats the argument of `update` for the same thing. That is how the library was built, so
`NothingLost` allows it.

## Bugs

Commit `0857b87f` has these, except for the first two, which were fixed before. "Run" is the name in `run_all.py`. It has
every bug fixed except this one.

| Name in `Fixed` | What goes wrong | Property | Run | Fixed by |
|---|---|---|---|---|
| `checks` | Checks that were added later are gone, so anybody can use the command | `NothingLost` | `DropsChecks` | [#37](https://github.com/zacker150/discord.py/pull/37) |
| `limits` | `max_concurrency` and cooldowns are gone, or start again | `NothingLost` | `DropsLimits` | [#29](https://github.com/zacker150/discord.py/pull/29) |
| `hooks` | The before and after hooks are gone. If the command is running, its after hook never runs | `NothingLost`, `AfterHookRuns` | `DropsHooks`, `AfterHookIsLost` | [#38](https://github.com/zacker150/discord.py/pull/38) |
| `Subcommands` | A group loses its subcommands | `NothingLost` | `DropsSubcommands` | [#39](https://github.com/zacker150/discord.py/pull/39) |
| `SlashGroup` | A hybrid group gets a new, empty slash group, and the bot keeps sending the old one | `TextAndSlashAgree`, `DiscordGetsIt` | `DropsSlashGroup`, `SlashGroupIsOld` | [#39](https://github.com/zacker150/discord.py/pull/39) |
| `Parent` | A command that was put into a group with `add_command()` forgets its group | `KnowsItsGroup` | `DropsParent` | [#39](https://github.com/zacker150/discord.py/pull/39) |
| `Refused` | An `update` that raises an error leaves the command half changed | `RefusedChangesNothing` | `RefusedHalfway` | [#39](https://github.com/zacker150/discord.py/pull/39) |
| `enabled` | A command that was turned off with `command.enabled = False` is on again. `extras` is reset as well | `NothingLost` | `DropsEnabled` | `Command._apply_update` |
| `HybridHalf` | A hybrid command that is not a group gets a new slash half, and the bot keeps sending the old one, with the old description, until the command is added again | `DiscordGetsIt` | `HybridHalf` | `HybridCommand._apply_update` |
| `OldAliases` | The command got new aliases while the bot had it. After `remove_command()`, the old aliases still run it | `RemovesItsNames` | `OldAliasStays` | `GroupMixin.remove_command` |
| `SlashArguments` | After `update(with_app_command=False)`, or `update(fallback=None)` during a use, a slash use gets no arguments. It fails, or runs with the default values. The checks of the slash command don't run either | `SlashUseHasArguments` | `SlashWithoutArguments` | `_get_running` in `hybrid.py` |
| `Forgets` | Each `update` starts from the arguments that the command was created with. So a second one undoes the first one | `NothingLost` | `Forgets` | `Command.update` |
| `Unbound` | A subcommand in a hybrid group of a GroupCog. The slash half that the bot gets has no cog until the cog is added. If `update(with_app_command=False)` takes it away from the command before that, in `__init__` or `cog_load`, then it never gets one. A slash use skips `interaction_check` and `cog_check`, then it fails, and no error handler of the cog is called | `SlashUseHasCog` | `NoCog` | `Cog.__new__` |

`Unbound` came from `Cog.__new__`, which looked for the slash half of each subcommand by its full name. In a GroupCog, this name
begins with the group of the cog, and that of the text command doesn't. Now each command of a cog copies its own slash half, and
puts it into that of its group. Groups go first. So nothing is looked up by name.

The model found `OldAliases` and `SlashArguments`.

## Known limits

These are not fixed. The model has a fix for the first one, and with it no property fails (runs `AllFixed...`).

| Name | What happens | Run |
|---|---|---|
| `GroupCogKeeps` | A GroupCog knows its slash commands from its creation. A hybrid command or group never gets its new name there, not even when the cog is added again | `GroupCogKeeps` |
| - | Turning the slash command off or on has no effect for the bot until the command is added again, and none at all in a GroupCog | left out of `Switch.cfg` |
| - | A slash command without a text command in a hybrid group, made with `@group.app_command.command()`, is gone if a subclass of the cog replaces the group. It belongs to the old slash group. Commands in an `app_commands.Group` that is replaced are gone, too | not in the model |

## Does the library do what the model does?

`tests/test_ext_commands_update_model.py` takes real commands through every step of the model. TLC writes the steps to
`graphs/`, and the test makes each call on a real bot. After each one, it reads the whole state off the bot, the command and
the command tree, and compares it with the model. This includes the bugs that are not fixed yet: `LIBRARY` in `graph.py`
says which ones are, and whoever fixes one has to add it there.

A slash use goes through `tests/fakes`: it checks that Discord would accept the commands, and makes the event for a use.

What the comparison does not cover:

- The graphs are a bit smaller than the configs. `SMALLER` in `graph.py` has the differences.
- `waitName`, `waitGuild` and `wasAdded` are not compared. If they were wrong, a later state would be.
- On the commits before [#39](https://github.com/zacker150/discord.py/pull/39), commands share a list of checks with their
  decorator. The test gives each its own list, since the model does not have that.

## Left out

- A callback that fails. It ends like one that returns, and its after hook runs. Direct tests have it, and
  `specs/command-concurrency` has the order of the after hook and the error handler.
- A name that was an alias before, or the other way round: the model has other values for names than for aliases.
  Direct tests have it.
- A use of a command that is turned off. `enabled` is a setting that has to stay, and no step looks at what it does.
  Direct tests have it.
- Copies of a command, and so several instances of a cog. Direct tests have them.
- Arguments that are handled like others in the model: `help`, `brief`, `usage`, `hidden` and so on are like the description.
  `case_insensitive` has direct tests.
- `guild_only`, autocomplete and other things that are set on the slash half itself. Direct tests have them.
- Calls that are refused, except for `update`: for example `add_command` with a name that is taken.
- Subcommands inside of subcommands, and the limit of 25. Direct tests have them.
- The fallback command of a hybrid group in a GroupCog, as to whether it has the cog. `SlashUseHasCog` is only about
  hybrid commands. Direct tests have the error handlers, autocomplete and cooldowns of the subcommand.
- How a cog class gets its commands. A class can replace the hybrid group of its base class, which is the same for the model.
  The test takes the commands of such a class through the steps of `Cogs`, too. Direct tests have the other replacements.
- `bot.tree.copy_global_to()`, which puts copies into the command tree.
- What other threads do. The library is not made for that.
- A name that changes while Discord still has the old one. People see that until the next sync, with or without `update`.

## Configs

`run_all.py` runs these six, and variants of them that leave out one fix each. None should find an error.

| Config | What changes | Distinct states |
|---|---|---|
| `Names` | names and descriptions, for every kind of command and every place | 2,592 |
| `Aliases` | names and aliases, and the command is removed | 1,984 |
| `SlashGroups` | fallback and guilds of a hybrid group | 4,080 |
| `Settings` | checks, hooks, limits and `enabled`, while the command is used | 36,016 |
| `Switch` | the slash half is turned off and on, while the command is used | 5,719 |
| `Cogs` | the same for a hybrid command in a GroupCog, and for one in a hybrid group there | 66 |

## Commands

TLC needs Java 11 and [tla2tools.jar](https://github.com/tlaplus/tlaplus/releases). All runs together take about a minute.

```sh
python run_all.py "java -cp tla2tools.jar tlc2.TLC -workers 2"         # every config, and each bug on its own
python run_all.py "java -cp tla2tools.jar tlc2.TLC -workers 2" Names   # one of them
python graph.py "java -cp tla2tools.jar tlc2.TLC"                      # write graphs/ again, after a change
python graph.py "java -cp tla2tools.jar tlc2.TLC" --check              # or only compare
python -m pytest tests/test_ext_commands_update_model.py               # in the main folder, needs no Java
```

