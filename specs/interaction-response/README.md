# Answering a Discord interaction: respond once, then follow up

When a user runs a slash command or clicks a button, Discord sends the bot an *interaction*. The bot must answer it
with exactly one *initial response* within 3 seconds. Discord refuses a second one (HTTP 400, code 40060). After the
first is accepted, the bot may send *follow-ups* for 15 minutes. A common first answer is a *defer*: the user sees
"thinking…" until a message follows.

The library remembers whether the initial response is done in one field, `InteractionResponse._response_type`.
`is_done()` reads it. The field is checked before the request is sent and set after the reply arrives. Most of what
goes wrong here happens between those two moments. The rest is in the error handlers that run afterwards.

`InteractionResponse.tla` is a model of this in TLA+. TLC, its checker, tries every possible order of events.

## What is modeled

| Part | Code |
| --- | --- |
| Discord: accepts one initial response, refuses the rest, 3 s and 15 min limits, may deliver an event twice | the outside world |
| `_response_type`: check, request, set | `defer`, `send_message`, `edit_message`, `send_modal`, `autocomplete`, `launch_activity`, `pong` of `InteractionResponse` in `discord/interactions.py` (all have the same shape) |
| Choosing between initial response, follow-up and channel message | `Context.send`, `DeferTyping.do_defer`, `Context.defer` in `discord/ext/commands/context.py` |
| Who can see a message: the first follow-up after a defer is private exactly if the defer was; every other message has its own flag | the outside world |
| Retries after a 5xx, one request at a time, the sleep when a rate limit is used up | `AsyncWebhookAdapter.request` in `discord/webhook/async_.py`, simplified |
| Error handlers and who calls them | `_from_interaction`, `_call`, `_call_context_menu`, `_dispatch_error` in `discord/app_commands/tree.py`; `_invoke_with_namespace` in `ext/commands/hybrid.py`; `Command.dispatch_error` in `ext/commands/core.py` |
| The `delete_after` background task | `inner_call` in `send_message`, `edit_message`, `InteractionMessage.delete`, `WebhookMessage.delete` |

Two tasks answer one interaction. One is the command. The other is a helper task it started, for example one that defers
automatically. Or it is the command run by a second delivery of the same event, which has its own
`InteractionResponse` object and knows nothing of the first.

A request can fail before Discord sees it, or after Discord accepted it. Discord can refuse it for its content. A timeout
can cancel a call wherever it waits. A cancelled request that was already on the wire can still reach Discord later.

*Private* means that only the user who ran the command can see the message (`ephemeral=True`).

The constant `Fixed` lists the bugs treated as fixed. Empty means the code as written.

## Bugs

All are reproduced against the real library by `repro/repro.py`. Only the network and the clock are fake.
Line numbers without a file are in `discord/interactions.py`; the other response methods repeat the same lines.

| Name | What happens | Where | Trigger | Property violated | Config |
| --- | --- | --- | --- | --- | --- |
| `LostAck` | Discord says "already acknowledged" (40060), but the library does not write it down. `is_done()` stays `False`, so every later answer is sent as an initial response and refused. After a defer the user sees "thinking…" and never gets a message. | `:900`, `:1093` | A timeout, a dropped connection or a retry hits a response that Discord had accepted | `KnownIsRecorded`, `UserGetsAnswer` | `MissingLostAck`, `MissingLostAckAnswer` |
| `RetryReported` | The reply to an accepted `ctx.defer()` is lost. The adapter sends it again and gets 40060. `defer()` raises and aborts a healthy command. | `context.py:848`; the retry is at `webhook/async_.py:217` | One 5xx reply at the wrong moment | `DeferCarriesOn` | `MissingRetryReported` |
| `SendRoute` | `Context.send` decides once between initial response and follow-up. If another response wins meanwhile, the message is lost and `send` raises. | `context.py:1138` | `ctx.send()` while another task sends or defers | `SendNotLost` | `MissingSendRoute` |
| `TypingRoute` | `ctx.typing()` means "defer unless already answered". If another task answers meanwhile, it raises and the `async with` body never runs. | `context.py:92` | Two tasks use `ctx.typing()`, or one sends | `TypingNotRefused` | `MissingTypingRoute` |
| `InFlight` | A second call does not notice that a first is under way. It raises `HTTPException` instead of the documented `InteractionResponded`. | `:892`, `:1085` | Two tasks respond at once | `RightException` | `MissingInFlight` |
| `HandlerTwice` | An error handler that raises an `AppCommandError`, usually by re-raising the one it got, runs a second time. The user sees the error message twice. The same happens to `CommandTree.on_error`. | `tree.py:1139`, `:1240`, `:1303` | `raise error` at the end of an error handler | `HandlersRunOnce` | `MissingHandlerTwice` |
| `OnErrorSkipped` | If the command's own error handler fails, the global handler (`CommandTree.on_error`, or `on_command_error` for hybrids) is never called. | `tree.py:1242`, `:1305`; `core.py:672` | The handler's own answer fails | `GlobalHandlerHears` | `MissingOnErrorSkipped` |
| `FailedFlag` | `Interaction.command_failed` stays `False` for a failed context menu command, and for a hybrid whose error handler raises. | `tree.py:1240`; `hybrid.py:540` | Any failing context menu; a hybrid's handler that fails | `FlagIsRight` | `MissingFailedFlag`, `MissingFailedFlagMenu` |
| `DeleteNoise` | `delete_after` promises that a failed deletion is silently ignored. Only `HTTPException` is. Any other failure ends the task with an unhandled exception in the log. | `:1113`, `:1259`, `:1649`; `webhook/async_.py:976`; the same line in `message.py:1303` | The connection drops, a reply is not valid JSON, or `RateLimited` is raised (`max_ratelimit_timeout`) | `DeleteIsQuiet` | `MissingDeleteNoise` |

## Proposed fixes

The model describes these. `proposed/fixes.patch` is a prototype. With it, `repro.py --fixed` shows none of the bugs and
all 416 existing tests pass. Pyright 1.1.394, the version CI pins, reports no errors in the changed files. The patch is
not applied to the library.

**The rule: 40060 proves that a response was accepted, not whose.** So the library never reports success after 40060. It
raises `InteractionResponded`. What happens next depends on two questions.

*Could the accepted response be our own?* Only if this response object has evidence:

- another call on the same object was accepted, or
- a request of this object ended without a clear answer: a timeout, a dropped connection, an unreadable reply or a 5xx.

A definite refusal, such as 50035 for an invalid body, is no evidence. A 40060 without evidence means that someone else
answered, for example the handler of a second delivery of the same event. `is_done()` then stays false, and
`Context.send`, `Context.defer` and `Context.typing` raise. The second run stops there, as it does today.

*Could something private become public, or lose its place?* `Context` goes on after a refusal only if the call is public
and the accepted response is not known to be a private defer. Otherwise it raises.

- `LostAck`: a new method, `_respond`, sends every initial response. It notes a request that ended without a clear answer
  in `_unclear`. A later 40060 then sets `_acknowledged`, and `is_done()` is true if that or the type is set. The type
  stays `None`, because it is not known. If the adapter retries inside one call, only the adapter knows of the first
  attempt. It passes that on with an attribute of the exception, `HTTPException._unclear`. This takes a few lines in
  `AsyncWebhookAdapter.request` and one attribute in `errors.py`.
- `InFlight`: `_respond` raises `InteractionResponded` for 40060, and for any other `HTTPException` if `is_done()` is true
  by then.
- `SendRoute`: `Context.send` catches `InteractionResponded` and, if both answers above allow it, sends a follow-up. It
  must rewind the files first, because the refused request has read them. TLC cannot see that; the prototype showed it.
- `TypingRoute`: `DeferTyping.do_defer` ignores `InteractionResponded` under the same conditions.
- `RetryReported`: `Context.defer` still raises if the interaction was answered *before* the call, as documented. If it
  finds out *during* the call, it returns under the same conditions. Follow-ups work then, and that is all a public defer
  is for.
- `HandlerTwice`: the task that runs `_call` passes an `AppCommandError` to `_dispatch_error` only if
  `Interaction.command_failed` is still false. If it is true, the handlers have run already. This needs `FailedFlag`.
- `OnErrorSkipped`: call the global handler in a `finally`, in `_call`, `_call_context_menu` and `Command.dispatch_error`.
  The last one also changes prefix commands, which have the same gap.
- `FailedFlag`: set `command_failed` in `_call_context_menu`, and in the `finally` of `_invoke_with_namespace`.
- `DeleteNoise`: `except Exception` instead of `except HTTPException` in the five deletion tasks.

A context menu's own handler still hears only failures of the menu itself. An error raised by
`CommandTree.interaction_check` goes to `CommandTree.on_error` alone, as it does today.

There is no lock in `InteractionResponse`. The adapter already sends these requests one at a time, and 40060 tells
the loser. A lock would add a deadlock: a translator that answers the interaction inside `autocomplete()` would wait for
itself.

### What users would notice

- These raise `InteractionResponded` instead of `HTTPException` with code 40060:
  - every method of `InteractionResponse` that sends a response: `defer`, `pong`, `send_message`, `edit_message`,
    `send_modal`, `autocomplete`, `launch_activity`
  - `Context.send(ephemeral=True)`, `Context.defer(ephemeral=True)` and `Context.typing(ephemeral=True)`
  - public `Context.send`, `Context.defer` and `Context.typing` that lose to a private defer, or to a response that is not
    this object's
- The same methods raise `InteractionResponded` instead of any other `HTTPException` if another call on the same object was
  accepted while they waited.
- **`except HTTPException` does not catch `InteractionResponded`**, which is a `ClientException`. A private subclass of
  both would be simple: about five lines, because neither base class defines `__slots__`. It keeps `code`, `status` and
  `interaction`. The patch does not include it.
- Public `Context.send`, `Context.defer` and `Context.typing` succeed in the cases listed under bugs.
- `is_done()` can become true although every call failed. `type` is then `None`.
- `CommandTree.on_error` and `on_command_error` run in cases where they were skipped, and once where they ran twice.

### What users can still lose

- **A message can appear twice.** If the reply to an accepted `ctx.send()` is lost and the adapter's retry gets 40060,
  `ctx.send()` sends a follow-up with the same content. It cannot tell whether the accepted response was its own. Losing
  the message would be the alternative. The buttons and `delete_after` belong to the second copy only
  (`LimitShownTwice`).
- **A second delivery can still answer** if one of its own requests ended without a clear answer. It may then believe
  that the accepted response is its own (`LimitDuplicateAfterFault`). A timeout while the request still waited for the
  adapter's lock counts as unclear too, although nothing was sent.
- **A second delivery can use up a private follow-up.** This is the same case with a private defer: the first delivery
  defers privately, the second one's request gets no clear answer, and its error handler sends a public message. That
  message takes the private place, and the first delivery's next message is public unless it asks to be private itself
  (`LimitDuplicateTakesPrivate`). It is the one known way in which the patch can publish a private message through
  `Context`. It needs a double delivery and a lost reply at once. Closing it would mean never to follow up on a lost
  reply, which is what `LostAck` is about.
- **A private answer is held back when in doubt.** After a lost reply, `ctx.send(ephemeral=True)` raises for the rest of
  the interaction, also in an error handler. A public one that loses to a private defer raises too. The user may keep
  seeing "thinking…", as today (`LimitPrivateAnswerHeldBack`).
- **A message can be lost if Discord answers 10062.** A response is accepted, its reply is lost, and the bot answers
  again more than 3 seconds later. The model covers two possible answers. With 40060 the message goes out as a follow-up.
  With 10062 ("Unknown interaction") the library cannot tell this from an interaction that was never answered, so
  `ctx.send()` raises. `LimitLateUnknown` shows it. **Which one Discord sends has not been verified.**
- **`interaction.response.*` still raises after a lost reply**, although the response may be visible. `is_done()` is then
  true, so follow-ups work. The view and `delete_after` of a raw `send_message` are not set up in this case.
- **User code that asks `is_done()` itself must know what was accepted.** If a public defer got lost and `is_done()` has
  become true, `followup.send(ephemeral=True)` is public. As written, `is_done()` stays false here and nothing is shown.
  The same holds for code that sends a public follow-up whenever it catches `InteractionResponded`: it can use up the
  private follow-up of another task's defer. As written, that `except` clause does not run here.
- **`is_done()` can be false right after a timeout**, although Discord accepted the response. Nobody has told the library
  yet.

These privacy problems exist today, and the patch does not change them. `LimitNeverPublic` shows that they need no fault:

- `ctx.send(ephemeral=True)` after a known public defer is public.
- A public `ctx.send()` after a known private defer uses up the private follow-up. The next message is public unless it
  asks to be private itself.
- `ctx.send(ephemeral=True)` more than 15 minutes after the interaction is an ordinary, public channel message.

### Wrong fixes

Each of these fails in the model.

| Idea | Why not | Config |
| --- | --- | --- |
| Treat 40060 as success of the own request | With a second delivery of the event, a message is reported as sent that nobody ever sees | `MutantTrust40060` |
| Follow up after every 40060 | A second delivery answers again, and its command body runs again | `MutantAlwaysOurs` |
| Count a definite refusal as evidence | The same, after an invalid first request | `MutantRefusalIsDoubt` |
| Record the caller's own type on 40060 | The type can be wrong | `MutantGuessType` |
| Let private calls go on too | The message can be public | `MutantPrivateCarriesOn`, `MutantDeferIsTrue` |
| Let public calls go on after a private defer | They use up its private follow-up, and the private message becomes public | `MutantEatsPrivateDefer` |
| Run a context menu's handler from `_dispatch_error` | It hears errors of `interaction_check` and can answer before the tree does | `MutantMenuHearsChecks` |
| Set `_response_type` before the request | `is_done()` is true too early, and follow-ups fail with 404 | `MutantNaiveClaim`, `MutantNaiveClaimFollowUp` |

## Depends on the webhook limiter

When a reply says that the rate limit is used up, the adapter of today sleeps before it returns, with its lock held. A
cancel in that sleep has two effects:

- The lock is never released. A deletion, a follow-up or the whole command then waits forever. This is bug `LeakedLock`
  of the webhook rate limit model (branch `tla/webhook-ratelimit`, `specs/webhook-ratelimit`).
- The reply was read, but `_respond` never sees it. The acknowledgment is lost, and `is_done()` stays false.

**`DeleteEnds`, `EveryCallReturns`, `CommandEnds` and `KnownIsRecorded` hold only with the fix of that model**, which
releases the lock later with `call_later` instead of sleeping. The constant `Limiter` selects one of them: `asis` or
`fixed`. `LimiterDelete`, `LimiterCall`, `LimiterCommand` and `LimiterForgets` show the four failures.

With that fix, nothing suspends between reading the reply and recording it. `repro/suspensions.py` counts suspensions with
a real aiohttp client and server on this machine (aiohttp 3.14.5), for both statuses, with and without an upload, and
with a server that answers before the upload ends. With today's adapter there is one if the limit is used up. With both
patches there is none. Both patches change `AsyncWebhookAdapter.request`: they conflict in two places, where the retry
must keep both the new sleep and `unclear = True`.

## Properties

| Property | In plain words |
| --- | --- |
| `DoneMeansAccepted` | If `is_done()` is true, Discord did accept a response. |
| `KnownIsRecorded` | Once Discord has said so of a response of this object, `is_done()` is true. |
| `RecordedTypeIsRight` | `InteractionResponse.type` is the accepted type or `None`, never a wrong one. |
| `RightException` | A caller that is refused because of another response gets `InteractionResponded`. |
| `SendNotLost` | A public `Context.send` never fails with 40060 or `InteractionResponded` if this object's own response was accepted, unless that was a private defer. |
| `TypingNotRefused` | The same for `ctx.typing()`. |
| `DeferCarriesOn` | The same for `ctx.defer()`, for a response it learned of during the call. |
| `DeferIsTrue` | When `ctx.defer()` returns, follow-ups work. When `ctx.defer(ephemeral=True)` returns, they are private. |
| `FallbackKeepsPrivate` | When `Context` goes on after a refusal, it never makes a private message public, and never uses up the private follow-up that another task was promised. Excepted is a second delivery with a request that got no clear answer. |
| `DuplicateStaysSilent` | An object whose requests all got clear answers never goes on after another object's response. |
| `SuccessIsReal` | An initial response that reports success was accepted. |
| `TwiceOnlyAfterLostReply` | One `send` call shows its message twice only if the reply to its first copy was lost. It says nothing about two deliveries; `DuplicateStaysSilent` does. |
| `FollowUpAfterAccept` | No follow-up is sent before Discord accepted a response. |
| `HandlersRunOnce` | One error runs the command's handler and the global handler at most once each. |
| `MenuHandlerHearsMenu` | A context menu's own handler never hears an error of `interaction_check`. |
| `GlobalHandlerHears` | If a command failed, the global handler was called. |
| `FlagIsRight` | `Interaction.command_failed` is true exactly if the command failed. |
| `DeleteIsQuiet` | A failed `delete_after` never becomes an unhandled exception. |
| `EveryCallReturns` | Liveness: every library call ends. |
| `CommandEnds`, `DeleteEnds` | Liveness: the command task and the deletion task end. |
| `UserGetsAnswer` | Liveness: after an accepted defer the user eventually gets a message, unless the error handler's own answer was hit by a fault or held back for privacy, or time ran out. After `interaction_check` refused a context menu, only `CommandTree.on_error` can answer; that answer is not modeled. |
| `UserGetsAnswerOrLate` | The same, but excusing an answer refused with 10062. |

Fairness: a task that can run eventually runs, and a request is eventually answered or fails. The model never forces a
fault, a timeout, the passing of time, or a call by the other task.

## Results

Every config gave the expected result. A failing run stops early, so its state count varies a little.

| Config | What it checks | Expected and observed | Distinct states | Time |
| --- | --- | --- | ---: | ---: |
| `InteractionResponse` | every bug fixed; slash and hybrid commands | no error | 425,476 | 04min 45s |
| `Privacy` | every bug fixed; private and public calls; hybrid commands | no error | 483,238 | 05min 24s |
| `ContextMenu` | every bug fixed; context menus | no error | 70,700 | 37s |
| `DuplicateEvent` | every bug fixed; Discord delivers the event twice; hybrid commands | no error | 205,000 | 02min 09s |
| `LateUnknown` | every bug fixed; Discord answers 10062 after 3 seconds | no error | 252,787 | 02min 38s |
| `LimiterToday` | every bug fixed, but not the limiter's; safety without `KnownIsRecorded` | no error | 299,690 | 12s |
| `AsWrittenCoverage` | nothing fixed; only types and termination are checked, so the whole state space is visited | no error | 238,950 | 01min 53s |
| `AsWrittenKeeps` | nothing fixed; the three properties that the code as written has and the fixes must keep | no error | 807,528 | 22s |
| `AsWritten` | nothing fixed (several properties fail; which one TLC meets first varies) | fails | 3,198 | 03s |
| `MissingLostAck` | all but `LostAck` | fails `KnownIsRecorded` | 4,211 | 02s |
| `MissingLostAckAnswer` | all but `LostAck` | fails `UserGetsAnswer` | 194,294 | 24s |
| `MissingRetryReported` | all but `RetryReported` | fails `DeferCarriesOn` | 5,429 | 01s |
| `MissingSendRoute` | all but `SendRoute` | fails `SendNotLost` | 3,925 | 02s |
| `MissingTypingRoute` | all but `TypingRoute` | fails `TypingNotRefused` | 6,484 | 02s |
| `MissingInFlight` | all but `InFlight` | fails `RightException` | 3,915 | 02s |
| `MissingHandlerTwice` | all but `HandlerTwice` | fails `HandlersRunOnce` | 21,068 | 02s |
| `MissingOnErrorSkipped` | all but `OnErrorSkipped` | fails `GlobalHandlerHears` | 3,918 | 01s |
| `MissingFailedFlag` | all but `FailedFlag` | fails `FlagIsRight` | 9,230 | 02s |
| `MissingFailedFlagMenu` | all but `FailedFlag` | fails `FlagIsRight` | 9,640 | 02s |
| `MissingDeleteNoise` | all but `DeleteNoise` | fails `DeleteIsQuiet` | 16,659 | 02s |
| `LimitShownTwice` | every bug fixed; a limit of the design | fails `NeverTwice` | 11,969 | 02s |
| `LimitLateUnknown` | every bug fixed; a limit of the design | fails `UserGetsAnswer` | 252,787 | 28s |
| `LimitNeverPublic` | every bug fixed; a limit of the design | fails `NeverPublic` | 1,023 | 01s |
| `LimitDuplicateAfterFault` | every bug fixed; a limit of the design | fails `OneAnswerPerEvent` | 11,806 | 02s |
| `LimitDuplicateTakesPrivate` | every bug fixed; a limit of the design | fails `FallbackNeverPublic` | 129,413 | 04s |
| `LimitPrivateAnswerHeldBack` | every bug fixed; a limit of the design | fails `UserGetsAnswerAnyway` | 162,500 | 19s |
| `LimiterDelete` | every bug fixed, but not the limiter's | fails `DeleteEnds` | 23,905 | 05s |
| `LimiterCall` | every bug fixed, but not the limiter's | fails `EveryCallReturns` | 15,348 | 04s |
| `LimiterCommand` | every bug fixed, but not the limiter's | fails `CommandEnds` | 23,206 | 04s |
| `LimiterForgets` | every bug fixed, but not the limiter's | fails `KnownIsRecorded` | 438 | 01s |
| `MutantTrust40060` | every bug fixed, plus a wrong idea | fails `SuccessIsReal` | 3,581 | 02s |
| `MutantAlwaysOurs` | every bug fixed, plus a wrong idea | fails `DuplicateStaysSilent` | 4,207 | 02s |
| `MutantRefusalIsDoubt` | every bug fixed, plus a wrong idea | fails `DuplicateStaysSilent` | 91,761 | 04s |
| `MutantPrivateCarriesOn` | every bug fixed, plus a wrong idea | fails `FallbackKeepsPrivate` | 34,368 | 03s |
| `MutantEatsPrivateDefer` | every bug fixed, plus a wrong idea | fails `FallbackKeepsPrivate` | 149,845 | 04s |
| `MutantDeferIsTrue` | every bug fixed, plus a wrong idea | fails `DeferIsTrue` | 5,558 | 02s |
| `MutantMenuHearsChecks` | every bug fixed, plus a wrong idea | fails `MenuHandlerHearsMenu` | 219 | 01s |
| `MutantGuessType` | every bug fixed, plus a wrong idea | fails `RecordedTypeIsRight` | 4,463 | 02s |
| `MutantNaiveClaim` | every bug fixed, plus a wrong idea | fails `DoneMeansAccepted` | 2 | 01s |
| `MutantNaiveClaimFollowUp` | every bug fixed, plus a wrong idea | fails `FollowUpAfterAccept` | 290 | 01s |

## Running it

```
cd specs/interaction-response
python run_all.py <path to tlc.py>                        # every config, compared with the expected result
python <path to tlc.py> -config MissingLostAck.cfg InteractionResponse.tla      # one config
../../.venv/Scripts/python repro/repro.py                 # the bugs, in this checkout
DISCORD_PY=<checkout with the patch> ../../.venv/Scripts/python repro/repro.py --fixed
DISCORD_PY=<checkout> ../../.venv/Scripts/python repro/suspensions.py
```

`tlc.py` only wraps `java -cp tla2tools.jar tlc2.TLC`.

## Is the model big enough?

`run_all.py` reports with `-coverage 1` which actions TLC never took in a config that passes. Each action is taken in some
passing config. `Sleep` and `LimitOver` exist only with today's limiter, in `LimiterToday`. `CheckRaise` does not apply to
hybrid commands, so `Privacy` and `DuplicateEvent` never take it.

Each property fails in some config above, with two exceptions. `TwiceOnlyAfterLostReply` and `UserGetsAnswerOrLate` are
the weaker forms of `NeverTwice` and `UserGetsAnswer`, which do fail. `TypeOK` only checks the model itself.

The normal bounds are 2 tasks, 2 faults, 2 attempts per request, 2 calls in the command and 1 in the other task. Each bug
needs at most 2 tasks and 2 faults. With every bug fixed, larger bounds also give no error:

| Raised to | Distinct states |
| --- | ---: |
| 3 faults; slash commands | 429,198 |
| 2 calls in the other task; slash commands | 695,856 |
| 2 calls in the other task; private calls, hybrid commands (safety only) | 1,548,885 |
| 3 faults; private calls, hybrid commands (safety only) | 911,750 |
| 3 calls in the command; all calls, slash commands (safety only) | 621,052 |
| 3 attempts and 3 faults; slash commands (safety only) | 474,438 |
| 3 faults; the event is delivered twice, private calls (safety only) | 659,644 |

More than two tasks were not tried. The adapter sends one request at a time per interaction, so a third task can only
wait like the second.

## Looked like bugs, but aren't

- **The `delete_after` task has no reference in the library.** Python may collect such a task. Here the event loop holds
  the timer or the socket it waits for, so it survives. `repro.py` checks this with forced collections.
- **`delete_after` longer than 15 minutes never deletes.** The token has expired by then. The documentation says failed
  deletions are ignored.
- **`Context.send` fails with "Unknown interaction" if nobody answered within 3 seconds.** That is Discord's limit, and
  the caller is told. The documented fallback to a channel message starts at 15 minutes.
- **`original_response()` returns an old copy after an edit.** The documentation says it is cached.
- **`Context.defer` raises when the interaction was already answered.** Documented; `typing()` is the forgiving one.
- **A second initial request is sent although it must fail.** It costs one refused request, and its answer is the only way
  to learn about another process or a second delivery.
- **A follow-up may appear twice** if its reply is lost and the adapter retries. The library retries every POST after a
  5xx.

## Assumptions TLC does not check

- Within 3 seconds, Discord answers 40060 if a response was accepted before, also when it repeats the same request.
- The first follow-up after a defer takes the defer's visibility, also if a public message comes first. Discord documents
  the first part.
- The webhook limiter never sleeps between reading a reply and returning it (see above).
- Error handlers answer with `Context.send`, or by the pattern "follow up if `is_done()`, else respond; on
  `InteractionResponded`, follow up if `is_done()` is true by then".
- Nobody sets `Interaction.command_failed` before an error is raised. If `interaction_check` did both, `HandlerTwice`'s fix
  would skip the handlers.

## Left out

- The adapter's other lock and rate limit bookkeeping, and the view store. They have their own models.
- Follow-up retries, message contents, attachments, and the `defer` types for components.
- Reading the sent message back with `original_response()` if a successful reply does not contain it.
- Group, cog and binding error handlers. They run in a row with the command's own handler and behave the same.
- Autocomplete errors: `_call` logs and drops them on purpose.
- A `delete_after` that is still pending when the client closes its HTTP session.
