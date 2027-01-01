# The translator of a command tree

A `Translator` turns the names and descriptions of slash commands into other languages. `CommandTree.set_translator` calls
its `load()`, installs it and calls `unload()` of the one before it. `CommandTree.sync` asks the installed translator for
every string and uploads the commands to Discord. `Client.close` calls `unload()` of the installed one.

`load()`, `unload()` and `translate()` are code of the bot. They can take any time, raise, be cancelled, and call the
library again. This folder holds a TLA+ model of what can happen meanwhile, and the 10 bugs that it shows in the library at
69436263, called the original library here. Three more came with the fix of one of them, and one was found later. A pull
request fixes each bug.

| File | Content |
|---|---|
| `CommandTranslator.tla` | The model. `Fixed` lists the bugs treated as fixed, so one model covers the original and the fixed library. |
| `*.cfg` | One setup per check, see "Configs". |
| `run_all.py` | Runs the configs and compares the results with the expected ones. |
| `traces.txt` | 240 random behaviors of the fixed model, which a test replays with the library. In 80 of them, syncs run while the commands change. |
| `traces.py`, `Traces.cfg`, `TracesSync.cfg` | Write `traces.txt`. |
| `../../tests/test_app_commands_translator.py` | Has a section for each bug, whose tests fail without its fix. |
| `../../tests/test_app_commands_translator_model.py` | Replays `traces.txt`, see "The model and the library". |

## What is modeled

- `set_translator` with each translator, with `None` and with the translator that is installed, several calls at once.
- `load()` and `unload()` that take any time, raise or are cancelled. They can also call `set_translator` or `Client.close`
  and wait for it.
- `Client.close` in its steps: its task is made, then voice, the translator, the sockets. A cancel can hit it in each step that
  the translator depends on, also before the task has run. After that, `close()` can be called again. `Client.clear` opens the
  client again.
- A `load()` or `unload()` that waits in `close()` for a closing that is cancelled, and a cancel during the `unload()` of the
  closing (`Repeats`). To keep the other configs small, only those whose name begins with `Waiting` and the replayed behaviors
  have these two.
- A `close()` with `asyncio.eager_task_factory` (`Eager`). Its task runs inside `create_task()` until it first waits for
  something, and nothing else runs meanwhile (`Alone`).
- A READY that comes while the client closes. Discord sends it once per session, as the answer to a login, and the client
  reads until a closing has closed the connection: also while it disconnects from voice, and between a closing that never ran
  and the next one. It resets most of what the client knows.
- `CommandTree.sync`, one string after another, several at once, with the order in which the uploads reach Discord.
- Commands that change while a sync reads them: an update, another subcommand, or an unload that empties a group. A change can
  also take everything back to how it was at the start, as a reload does that fails.

Everything runs on one event-loop thread. Code between two awaits is therefore one step.

## Properties

| Property | In plain words |
|---|---|
| InstalledIsLoaded | The installed translator is loaded, and its `load()` or `unload()` doesn't run. |
| UnloadedOnce | `unload()` is called at most once for each `load()` that succeeded. |
| LoadedOnce | A translator that is loaded is not loaded again. |
| NothingLost | A translator that is loaded and not installed doesn't stay so: its `unload()` begins in the same step. |
| OneHook | Only one `load()` or `unload()` of a translator runs at a time. |
| NewestDecides | The result is the same as if the calls had run one after another, in the order in which they began. |
| CloseLeavesNothing | After `close()`, nothing is installed that a call from before its end has set. That holds for a `close()` after one that was cancelled, too. |
| WaitEndsClosed | A `close()` that waits for a closing that another call has begun ends when the client is closed, also if that closing is cancelled. |
| SyncIsWhole | All translations of an upload come from one translator that stayed loaded meanwhile. |
| SyncIsOneState, SyncIsItsStart | An upload describes the commands as they were at one moment, and that is when `sync()` was called. |
| SyncNeverBreaks | A sync doesn't end with an undocumented error. |
| SyncKeepsTranslations | A sync that begins while the client closes uploads nothing if the closing, or one before it that was cancelled, has removed the translator, or if `set_translator()` came too late. |
| SyncRefusedOnlyThen | `sync()` refuses to begin for no other reason. A bot without a translator can sync while it closes. |
| CloseReturns, CallsReturn, SyncReturns | `close()`, `set_translator()` and `sync()` end. |

The last line says that something does happen (liveness). It assumes that `load()`, `unload()` and `translate()` end
once what they wait for has ended. A `close()` whose `unload()` never ends doesn't end either.

InstalledIsLoaded and NothingLost together say that each `load()` that succeeded gets exactly one `unload()`, at the latest in
`close()`. One that raises or is cancelled counts, because it was called.

## Bugs

Lines are those of the original library. All were reproduced with the real library.

| Name | What goes wrong | Trigger | Where | Severity | Fix | Property |
|---|---|---|---|---|---|---|
| UnloadedStays | The unloaded translator stays installed. Commands use it, and it is unloaded a second time. `unload()` that calls `set_translator()` ends in a `RecursionError` | `load()` of the next one takes time, raises or is cancelled, or `unload()` does | `tree.py` 1089-1097 | medium | load the new one first, then swap, then unload the old one | InstalledIsLoaded, UnloadedOnce |
| LateLoadWins | An older call replaces the translator of a newer one, or installs one after `set_translator(None)` or `close()` | `load()` of the older one takes longer | `tree.py` 1096 | medium | number the calls, and unload a translator whose `load()` ends after a newer call has decided | NewestDecides, CloseLeavesNothing |
| SameTwice | One translator is loaded twice, or is unloaded while it is installed | two calls with the same translator at once | `tree.py` 1089-1097 | low | refuse the second call with a `ClientException` | InstalledIsLoaded, OneHook |
| CloseKeepsIt | The client that is opened again has an unloaded translator, and the next `close()` unloads it again | `close()`, `clear()`, `start()` | `state.py` 344-345 | medium | `close()` removes the translator, like `set_translator(None)` | CloseLeavesNothing, UnloadedOnce |
| SetWhileClosing | A translator is loaded and never unloaded | `set_translator()` while the client closes, after the translator's step | `tree.py` 1096 | low | don't load it | CloseLeavesNothing |
| CancelledClose | The translator is never unloaded | the closing is cancelled while it disconnects from voice, for example at the end of `asyncio.run()` | `state.py` 337-345 | low | a `finally` | CloseLeavesNothing |
| EagerClose | A translator that is set by `unload()` during `close()` stays installed and loaded. `is_closed()` is false there, and a cleanup that calls `close()` begins to close again | `asyncio.eager_task_factory`, and a cleanup that calls the library before it waits for anything | `client.py` 902 | low | the closing task stores itself as `_closing_task` before the first cleanup | CloseLeavesNothing |
| ClosingNeverRan | Nothing is cleaned up: the translator stays loaded, and the connection and the HTTP session stay open. Every later `close()` only raises `CancelledError` | every task is cancelled in the moment after `close()` was called, for example at the end of `asyncio.run()` | `client.py` 877 | low | a `close()` that follows a cancelled one, or waits for it, closes the client | CloseLeavesNothing, WaitEndsClosed |
| SyncMixes | Some commands are uploaded without translations, and `sync()` reports success | the translator is replaced while `sync()` translates | `tree.py` 1141-1145 | medium | translate again with the new one, or raise `TranslationError` if there is none, also if the sync begins while the client closes | SyncIsWhole, SyncKeepsTranslations |
| GroupChanges | `sync()` raises `RuntimeError: dictionary changed size during iteration` | a command is added to a group or removed while `sync()` translates it | `commands.py` 1751 | low | go through a copy of the list | SyncNeverBreaks |
| LateReady | Commands are uploaded without translations while the client closes, and `sync()` reports success | READY comes during the closing, after the translator was removed, and then `sync()` begins | `state.py` 409 at 96ee1972 | low | only a new opening resets the note that the closing has removed a translator | SyncKeepsTranslations |
| ClosesAgain | the same in the model, which has no HTTP session. The cancelled closing has closed the library's own one, so `sync()` raised a `RuntimeError` there | the closing is cancelled during `unload()`, `close()` is called again, and then `sync()` begins | `state.py` 365 at 96ee1972 | low | a closing that finds no translator keeps the note of the one before it | SyncKeepsTranslations |
| SetTooLate | the same | `set_translator()` returns while the client closes, and then `sync()` begins, for example both in a `setup_hook` while another task calls `close()` | `tree.py` 1103 at 96ee1972 | low | `set_translator()` then makes the note | SyncKeepsTranslations |
| SyncTears | An upload has an old description with translations of the new one, or a group without its subcommands, and `sync()` reports success | the commands change while `sync()` translates | `tree.py` 1182, `commands.py` 755-779, 1736-1757 at 96ee1972 | medium | copy the commands when `sync()` is called | SyncIsOneState, SyncIsItsStart |

LateReady, ClosesAgain and SetTooLate are not in the original library. The fix of SyncMixes made the note. It was erased by a READY
and by another closing, and it was not made for a translator that comes too late.

In the original library UnloadedStays and LateLoadWins together also lose a translator: it is loaded, and nothing ever unloads
it (`OverlapLeaks.cfg`). One more bug has nothing to do with order and is not in the model: a translator that is empty,
such as a subclass of `dict`, was treated as none.

## Decisions

The documentation doesn't say these things. With every fix, the library does this:

- **A failed `load()` changes nothing.** The translator from before stays installed and loaded. Nothing is lost that way. To
  make that possible the new translator is loaded before the old one is unloaded. The original order was the opposite. It
  matters to translators that share something, such as a global variable that `unload()` clears.
- **A failed `unload()` of the old translator is raised, and the new one is installed.** `unload()` is not called again.
- **Setting the installed translator again reloads it**, as the documentation implies. No other order than `unload()`, `load()`
  is possible then, so no translator is installed meanwhile, or afterwards if one of them fails.
- **No call waits for another one.** A lock would be simpler, but `load()` or `unload()` that calls `set_translator()` would
  wait for itself forever (`MutantLock.cfg`), and `close()` with it (`MutantLockClose.cfg`). An overtaken call returns
  normally, as if its translator had been installed and replaced.
- **`close()` doesn't wait for a `load()` that another call runs.** That translator is unloaded as soon as it is loaded.
- **A `close()` after one that was cancelled does everything again.** What is done already does nothing the second time. That
  also helps if the cancellation came later and cut a step short: the call raised `CancelledError` for good then, too.
- **The call that has begun a cancelled closing raises `CancelledError`. Calls that wait for it begin another closing.** The
  first of them does, and the others wait for that one. A call that is cancelled itself always raises. The same holds for the
  end of `async with client`.
- **`sync()` uploads the commands as they were when it was called.** It doesn't start again if they change, as it does for a new
  translator. A sync during a reload would then find the commands gone, and take them away from Discord. Starting again if the
  commands differ at the end isn't enough either: after a failed reload they are the same as before, but a part was read in
  between (`MutantCompareAfter.cfg`). For the same reason it doesn't copy them again when it starts again for a new translator
  (`MutantCopiesAgain.cfg`).
- **The copies share what the library replaces and never changes**: choices, `extras`, permissions, checks. Code of the bot that
  changes such an object in place during a sync, for example with `choices.append`, still changes the upload.
- **`sync()` doesn't wait either.** If the translator is removed meanwhile, or the client closes, it raises `TranslationError`
  and uploads nothing.

## The model and the library

TLC picks random behaviors of the fixed model. The test does the same things to the real library, one step after another:
it lets a certain `load()` raise, cancels the closing, or answers an upload. After each step it compares what can be seen:

- the installed translator, and which ones are loaded
- for each call, whether its `load()` or `unload()` runs and of which translator, or how the call ended
- for each sync, which translator it asks for which string, whose translations it uploads and from which state of the
  commands, or how it ended
- how far the closing is

The model and the library have to agree in every step. `UnloadStepEnds` is the only step that the test leaves out, because the
library does it together with the one before it. The test doesn't show that the library can do nothing else: it covers
only the behaviors in the file. 3,600 more were replayed once without a difference.

## Known limits

Each has a config that shows it.

- Two syncs at once can reach Discord in any order, and the last one to arrive stays. The documentation promises no order
  (`LimitNewestSync.cfg`).
- `translate()` can still be called after `unload()`, by a sync, `Interaction.translate` or an autocomplete that has begun
  before (`LimitAskedAfterUnload.cfg`). A sync throws the result away. An interaction can get no translation or an
  error, once. To prevent this, `unload()` would have to wait for `translate()`, which can call `set_translator()` or never end.
- After `close()` there is no translator. `Interaction.translate` returns `None` then, and a client that is opened again
  needs `set_translator` before its next `sync()`, which otherwise uploads the commands without translations.
- If the closing is cancelled before its task has run, nothing is cleaned up until somebody calls `close()` again. Python doesn't
  run a cancelled task that hasn't begun, not even its `finally`. `clear()` only looks whether the closing task is done. Without
  a second `close()`, it opens the client again with the old translator, which the next `close()` unloads.
- If a cleanup raises after the closing was cancelled, the closing counts as failed, not as cancelled. Every later `close()` raises
  that error and repeats nothing. Voice clients that the cancelled step left connected stay so.
- `start()` can return before a repeated closing is done, because it waits only for the closing that it finds at its end. Wait for
  `close()` before `clear()`, which raises a `ClientException` until then.
- `close()` in another event loop than the one of the client takes the client along only if the old loop is closed. If that one is
  only paused, the cleanups can't wait for events.
- If the closing is cancelled after that, `unload()` still runs. If it never ends, or waits for a task that `asyncio.run()` has just
  cancelled, the program doesn't exit. That is the assumption above that `unload()` ends.
- If a reload of the installed translator fails, none is installed (`LimitFailedReload.cfg`).
- A sync that begins while the installed translator is being reloaded uploads the commands without translations
  (`LimitSyncDuringReload.cfg`).

Outside the model: a `translate()` that always sets a translator makes `sync()` start again forever. One translator in two clients is loaded by both, each `unload()` included. A `load()` or `unload()` that waits
for another task is covered only if that task does nothing but call `set_translator` or `close`.
Without the fix of EagerClose, a cleanup that calls `close()` begins another closing. The model leaves that out. The tests cover
it. With `Repeats`, two more things are left out: a waiting `close()` that is cancelled itself, and a new `close()` that begins the
repeated closing before the first waiting call does.

## Configs

TLC with 4 workers. State counts of failing runs vary a little, because TLC stops at the first error.

| Config | Setup | Result | Distinct states |
|---|---|---|---|
| CommandTranslator | every bug fixed; 2 translators, 3 calls, one `close()`, 1 fault | no error | 510,998 |
| Reopen | the same with two `close()` and 2 calls | no error | 1,022,707 |
| Sync | one sync, 2 calls, one `close()`, one READY, commands that change twice | no error | 1,953,137 |
| SyncReopen | one sync, 2 calls, two `close()`, one READY: the closing is cancelled and repeated, or the client is opened again. Only safety | no error | 8,231,621 |
| TwoSyncs | the same with two syncs and one change, only safety | no error | 36,432,223 |
| MoreCalls | 4 calls, one `close()`, only safety | no error | 7,878,648 |
| MoreTranslators | 3 translators | no error | 1,793,141 |
| Eager | the main config with `asyncio.eager_task_factory` | no error | 174,864 |
| Waiting | the main config with `Repeats`, which takes one `set_translator` call away: see below | no error | 360,205 |
| WaitingReopen | `Waiting` with two `close()`, which takes another one away | no error | 430,490 |
| WaitingEager | `Waiting` with `asyncio.eager_task_factory` | no error | 46,112 |
| WaitingMore | the same with 2 faults and one more call for the step of a closing, only safety | no error | 9,430,046 |
| MoreFaults | 3 faults | no error | 1,950,522 |
| AsWritten | none of the fixes | InstalledIsLoaded violated | 17 |
| UnloadedStays | every other bug fixed | InstalledIsLoaded violated | 231 |
| UnloadedStaysTwice | every other bug fixed | UnloadedOnce violated | 157 |
| LateLoadWins | every other bug fixed | NewestDecides violated | 317 |
| LateLoadWinsClosed | every other bug fixed | CloseLeavesNothing violated | 34,124 |
| OverlapLeaks | without the fixes of UnloadedStays and LateLoadWins | NothingLost violated | 1,620 |
| SameTwice | every other bug fixed | InstalledIsLoaded violated | 134 |
| SameTwiceHooks | every other bug fixed | OneHook violated | 16 |
| LoadedTwice | without the fixes of UnloadedStays and SameTwice | LoadedOnce violated | 3,107 |
| CloseKeepsIt | every other bug fixed | CloseLeavesNothing violated | 19,780 |
| CloseKeepsItTwice | every other bug fixed | UnloadedOnce violated | 1,504 |
| SetWhileClosing | every other bug fixed | CloseLeavesNothing violated | 111,515 |
| CancelledClose | every other bug fixed | CloseLeavesNothing violated | 7,735 |
| EagerClose | every other bug fixed, with `asyncio.eager_task_factory` | CloseLeavesNothing violated | 34,105 |
| ClosingNeverRan | every other bug fixed | CloseLeavesNothing violated | 2,664 |
| WaiterGivesUp | every bug fixed, but calls that wait get the cancellation of the closing | WaitEndsClosed violated | 7,367 |
| SyncMixes | every other bug fixed | SyncIsWhole violated | 3,226 |
| SyncAfterClose | every other bug fixed | SyncKeepsTranslations violated | 627 |
| LateReady | every other bug fixed | SyncKeepsTranslations violated | 1,435 |
| ClosesAgain | every other bug fixed, two `close()` | SyncKeepsTranslations violated | 7,517 |
| SetTooLate | every other bug fixed | SyncKeepsTranslations violated | 622 |
| SyncTears | every other bug fixed | SyncIsOneState violated | 4,089 |
| GroupChanges | every other bug fixed | SyncNeverBreaks violated | 548 |
| MutantLock | a lock around the whole call | CallsReturn violated | 11,816 |
| MutantLockClose | the same | CloseReturns violated | 19,428 |
| MutantSyncWaits | a sync that waits for the next translator | SyncReturns violated | 18,937 |
| MutantFlagStays | nothing resets the note, two `close()` | SyncRefusedOnlyThen violated | 12,744 |
| MutantCopiesAgain | a sync that starts again copies the commands again | SyncIsItsStart violated | 27,881 |
| MutantCompareAfter | SyncTears is not fixed, and a sync starts again if the commands differ at its end | SyncIsOneState violated | 8,740 |
| LimitNewestSync | every bug fixed | LimitNewestSync violated | 229 |
| LimitAskedAfterUnload | every bug fixed | LimitAskedAfterUnload violated | 3,189 |
| LimitFailedReload | every bug fixed | LimitFailedReload violated | 131 |
| LimitSyncDuringReload | every bug fixed | LimitSyncDuringReload violated | 95 |

In the configs without an error every action is taken, except those that the config rules out: syncs in the ones without
syncs, `GetLock` and `SyncWakes`, which belong to the mutants, `Reopen` in those with one `close()`, `Ready` in those without a READY, and `CloserWaits`, which
only `EagerClose` takes: with its fix there is no such moment. `Eager` also rules out `CloserStarts` and
`CloserNeverRuns`, because an eager closing has always begun, and `CloseAgain`, which then needs a second `close()`.
The same with two `close()` takes it and finds no error either: 85,961 states.

`Calls` in a config counts the `set_translator` calls plus one for the step of each `close()`. With `Repeats`, each fault that can
still come keeps one more back, because it can lead to one more closing. `MoreCalls` has one more than
the main config and finds nothing else.

## How to run

```
python run_all.py "java -cp /path/to/tla2tools.jar tlc2.TLC -workers 4"
python traces.py "java -cp /path/to/tla2tools.jar tlc2.TLC" --count 160
python -m pytest ../../tests/test_app_commands_translator.py ../../tests/test_app_commands_translator_model.py
```

To replay other behaviors than those in the repository, write them with `traces.py --seed 2 --out FILE` and set the environment
variable `TRANSLATOR_TRACES` to the file.
