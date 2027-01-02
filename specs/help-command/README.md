# The help command: whose answer is it

A bot has one help command, `!help` by default. Its class, `HelpCommand`, has everything that an answer needs: the
`Context` of the use (who asked, and where), and a *paginator* that collects the lines of the answer. That can only belong
to one use. So each use makes a copy of the object, and the documentation promises that this prevents mix-ups.

The bot only knows one command, though: `_HelpCommandImpl` in `discord/ext/commands/help.py`. It has the limits and the
checks that all uses share. In commit `69436263` it also holds what belongs to the use that came last.

Two models in TLA+ describe this. TLC, their checker, tries every possible order of events. They found twelve bugs in that
commit. "As written" in this folder means that commit. Two more, `LoggedCog` and `OldName`, came with the fixes of the others.

## Terms

- *Check*: a function that decides whether somebody may use a command. Like most code of a bot, it can wait, for example for
  a database. Meanwhile the bot handles other messages.
- *Cog*: a class that groups commands. It can have a check, hooks and an error handler for all of its commands. A bot can
  put its help command into a cog with `help_command.cog = cog`.
- *Hook*: code that runs before or after a command.
- *Converter*: code that turns the text of an argument into an object.
- `Context.send_help()`: another command answers with the help text. It uses only the help object, not the command.

## What is modeled

| Model | What it covers | Code |
| --- | --- | --- |
| `HelpUse.tla` | Uses of one help command that overlap, from the first check to the last error handler, while the bot moves it between cogs or replaces it. | `_HelpCommandImpl` and `HelpCommand.copy` in `help.py`, `Context.send_help`, `Context.invoke`, `Context.reinvoke`, and what they go through in `Bot.invoke` and `Command` |
| `HelpRegistration.tla` | Which help command a bot has, what it is called, and which checks and cog it has. | The setter of `Bot.help_command`, `_add_to_bot`, `_remove_from_bot`, `add_check`, the setter of `HelpCommand.cog`, `Command.update` |

In `HelpUse.tla` a use starts in one of four ways (`Kinds`): a user writes `!help`, another command calls `send_help`, another
command calls `ctx.invoke(help)`, or an error handler calls `ctx.reinvoke()` after a use was refused. It waits wherever
code of the bot can wait: the check that runs once, the check of the bot, the check of the cog, two checks of the help
command itself, the slot of `max_concurrency`, a converter, the before hooks, the checks of the listed commands, sending,
the after hooks, and both error handlers. Each wait can end well, with an error, or because the task is cancelled. Other
uses, and changes of the cog, can happen during each wait.

Nothing in `HelpRegistration.tla` waits. There the order of the calls matters.

Not modeled:

- Cooldowns. They are on the shared command like `max_concurrency`, and `specs/command-concurrency` has them.
- Aliases of the help command, and bots with `case_insensitive=True`. The tests in the section "OldName" cover them.
- Several pages. `send_pages` sends them one after the other from a copy.
- Code of a subclass that changes the original help command during a use.
- A `Context` that is used for two overlapping uses of the help command.

## Properties

| Property | Meaning |
| --- | --- |
| `AnswersItsOwnUser` | The copy that answers a use is the one that was made for it, so the answer goes to its channel |
| `OwnLines` | An answer has only lines that were written for it |
| `ErrorsReachOwnHandler` | `on_help_command_error` is called on the copy of the use that failed |
| `ErrorsAreSeen` | The bot logs an error if neither `on_help_command_error` nor the cog's handler got it, and no other error |
| `NoCrash` | No use ends with a `TypeError` or `AttributeError` of the library |
| `CogCheckRuns` | The check runs of the cog that the help command was in when the use began |
| `OwnChecksRun` | Both checks above `command_callback` run |
| `StaysInCog` | `help_command.cog` is what the bot has set |
| `StaysInCogAtRest` | The same, but only while no use parses its arguments |
| `HooksPaired` | If the before hook of a cog ran, then the after hook of the same cog runs, and the other way around |
| `CancelReachesCaller` | If a task is cancelled during `send_help`, it does not go on. Whoever awaits `bot.invoke` for a cancelled `!help` gets the `CancelledError` |
| `LimitHolds` | One use at a time has the slot of `max_concurrency` |
| `SlotComesBack` | Nobody has the slot when no use runs |
| `UsesEnd` | Every use ends, if the code that it waits for does (liveness) |
| `OwnCommandsStay` | A new help command doesn't remove other commands of the bot |
| `RefusedChangesNothing` | If the name of a new help command is taken, the bot keeps the one that it has |
| `OneHelpCommand`, `AssignedIsRegistered` | The bot has exactly the help command that was assigned last |
| `ChecksStay` | Checks from `add_check` stay |
| `CogListsItsHelp` | `cog.get_commands()` has the help commands in the cog, each once |

## Bugs

The constant `Fixed` lists the bugs treated as fixed. Empty means commit `69436263`, and line numbers are those of that
commit. Those without a file are in `discord/ext/commands/help.py`. "Run" is a name in `run_all.py`. It has every bug
fixed except this one. [#39](https://github.com/zacker150/discord.py/pull/39) fixed `CheckOrder` for every kind of command.
The line numbers of `LoggedCog` and `OldName` are those of commit `42bdac57`.

| Name | What happens | Where | Trigger | Property | Run |
| --- | --- | --- | --- | --- | --- |
| `OwnCopy` | The answer goes to somebody else's channel, with their permissions. The user who asked gets nothing. | `:262` | Two users write `!help` at the same time, and a check or hook waits | `AnswersItsOwnUser` | `SharedCopy` |
| `OwnCopy` | `ctx.reinvoke()` fails, if nobody has used the help command yet. Otherwise it answers the last user again. | `:253` | A use was refused before its copy was made | `NoCrash` | `SharedCopyReinvoke` |
| `OwnHandler` | The error of one use goes to the copy of another one, or, if nobody used the help command before, to no copy at all | `:268`, `:270` | A check of the bot refuses a use | `ErrorsReachOwnHandler` | `SharedHandler` |
| `OwnHandler` | The handler gets the wrong number of arguments. The user's error is lost in a `TypeError`. | `:268`, `:324` | The help command enters or leaves a cog during a use | `NoCrash` | `SharedHandlerCog` |
| `OwnPages` | An answer has lines that were written for another one | `:405` | `paginator=` was passed, which all copies share | `OwnLines` | `SharedPages` |
| `CogStays` | The help command is in no cog while somebody's argument is parsed, and is back in the old one afterwards, even if the cog was removed | `:278`, `:282` | A converter in an override of `command_callback` waits | `StaysInCog`, `StaysInCogAtRest` | `HiddenCog`, `HiddenCogComesBack` |
| `CogStays` | Somebody whom the cog's check refuses gets an answer | `:278` | The same, and another user asks meanwhile | `CogCheckRuns` | `HiddenCogSkipsCheck` |
| `CogHooks` | The cog's before hook runs, but not its after hook, or the other way around | `core.py:1025`, `:1048` | The cog is removed during a use | `HooksPaired` | `UnpairedHooks` |
| `LoggedCog` | An error that no handler got is not logged, or one that the cog handled is logged as if nobody had | `bot.py:540` by way of `context.py:452` | The use fails, and meanwhile the help command entered a cog with a `cog_command_error`, or left one | `ErrorsAreSeen` | `UnseenError` |
| `DirectUse` | `TypeError`: the callback gets the cog as an argument | `core.py:734` | `ctx.invoke(bot.get_command('help'))`, and the help command is in a cog | `NoCrash` | `DirectUseInCog` |
| `CheckOrder` | One of two checks runs twice, and the other one never | `core.py:563` | Two checks above `command_callback`, and another use starts while the first one waits | `OwnChecksRun` | `CheckSkipped` |
| `SendCancel` | A command that was cancelled during `send_help` goes on. A time limit around `send_help` is ignored. | `core.py:263` by way of `context.py:608` | The task is cancelled | `CancelReachesCaller` | `CancelSwallowed` |
| `HidesCancel` | The same for whoever runs a use of `!help` itself, for example a loop. [command-concurrency](../command-concurrency/README.md#a-cancelled-use) has this bug for every command. | `core.py:263`, `:367` | The task is cancelled in the callback or an error handler | `CancelReachesCaller` | `CancelHidden` |
| `KeepsChecks` | A check from `add_check` is gone, so everybody can use the help command | `:328`, `:410` | `add_check` before the help command is given to the bot, or `update` afterwards | `ChecksStay` | `ChecksDropped` |
| `OnlyOwnCommand` | The bot's own command `help` is removed | `:414` | The bot replaced the help command by a command of its own, and then sets `help_command = None` | `OwnCommandsStay` | `OthersRemoved` |
| `OnlyOwnCommand` | The bot has no help command at all, and `bot.help_command` says it has | `bot.py:1447` | The name of the new one is taken | `RefusedChangesNothing` | `RefusedHalfway` |
| `OldName` | The same, or the bot has its help command under another name than before | `bot.py:1463` | The name of the new one is taken, and `Command.update` has changed the name of the old one | `RefusedChangesNothing` | `RefusedRenamed` |
| `OwnListing` | The cog lists the help command that was removed, and not the new one | `:319` | `new.cog = cog`, then `bot.help_command = new`, and the old one was in the same cog | `CogListsItsHelp` | `OthersListing` |

## Running

```sh
python run_all.py "java -XX:+UseParallelGC -cp tla2tools.jar tlc2.TLC -workers 2"
```

This runs all fixed configs, then the library as written, then each bug alone, then mistakes that a fix could make
(`Wrong`), such as a limit for each use. It compares the results with what is expected. It also shows that each step of the
models can happen ("never taken: -"), and that each property can fail.

| Config | States |
| --- | --- |
| `Kinds`: two uses of any kind, one change of the cog, two errors | 307,294 |
| `Moves`: two uses, two cogs, two changes, one error | 1,129,560 |
| `Limited`: three uses that share a slot, one error | 59,520 |
| `Registration`: two help commands with one name, six calls | 16,733 |
| `RegistrationOtherName`: the same with two names | 16,750 |

## Does the library do that?

`tests/test_ext_commands_help_model.py` takes a real bot through every step of smaller models, and compares what can be seen
after each one: where each use waits, which copy answers, which lines it sends, which checks, hooks and handlers ran, which
errors are in the log, and which cog the help command is in. `graphs/` has the steps, so this needs no Java. `graph.py` makes them from the models, and
its `LIBRARY` says which bugs are fixed in the library. A test fails if somebody changes a model and not the graphs.

With `--big`, `graph.py` also makes `moves`: two uses while the help command enters and leaves a cog. The tests use it if it is
there. Its size depends on which bugs are fixed. It has 101,584 steps in commit `69436263`, which take about three minutes, and
7,081 with all of them fixed.
