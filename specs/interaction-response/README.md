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
| Retries after a 5xx, one request at a time, the sleep when a rate limit is used up | `AsyncWebhookAdapter.request` in `discord/webhook/async_.py`, simplified |
| Error handlers and who calls them | `_from_interaction`, `_call`, `_call_context_menu`, `_dispatch_error` in `discord/app_commands/tree.py`; `_invoke_with_namespace` in `ext/commands/hybrid.py`; `Command.dispatch_error` in `ext/commands/core.py` |
| The `delete_after` background task | `inner_call` in `send_message`, `edit_message`, `InteractionMessage.delete`, `WebhookMessage.delete` |

Two tasks answer one interaction. One is the command. The other is a helper task it started, for example one that defers
automatically. Or it is the command run by a second delivery of the same event, which has its own
`InteractionResponse` object and knows nothing of the first.

A request can fail before Discord sees it, or after Discord accepted it. Discord can refuse it for its content. A timeout
can cancel a call wherever it waits. A cancelled request that was already on the wire can still reach Discord later.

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
| `DeleteNoise` | `delete_after` promises that a failed deletion is silently ignored. Only `HTTPException` is. A dropped connection ends the task with an unhandled exception in the log. | `:1113`, `:1259`, `:1649`; `webhook/async_.py:976`; the same line in `message.py:1303` | The connection drops during the deletion | `DeleteIsQuiet` | `MissingDeleteNoise` |

## Proposed fixes

The model describes these. `proposed/fixes.patch` is a prototype. With it, `repro.py --fixed` shows none of the bugs and
all 416 existing tests pass. It is not applied to the library.

**The rule: 40060 proves that a response was accepted, not whose.** It may be this call's own earlier attempt, another
task's, or one from a second delivery of the event. So the library never reports success after 40060.

- `LostAck`: on 40060, set a new flag `_acknowledged`. `is_done()` is true if the flag or the type is set. The type stays
  `None`, because it is not known. The documentation of `InteractionResponse.type` must say so.
- `InFlight`: if a request ends with an `HTTPException` and `is_done()` is true by then, raise `InteractionResponded`.
  Both live in one new method, `_respond`, that all response methods use.
- `SendRoute`: `Context.send` catches `InteractionResponded` and sends a follow-up. It must rewind the files first,
  because the refused request has read them. TLC cannot see that; the prototype showed it.
- `TypingRoute`: `DeferTyping.do_defer` ignores `InteractionResponded`.
- `RetryReported`: `Context.defer` still raises if the interaction was answered *before* the call, as documented. If it
  finds out *during* the call, it returns: whoever answered, follow-ups work now, and that is all a defer is for.
  `Context.defer(ephemeral=True)` still raises, because the accepted answer may be public, and then the next message would
  be too.
- `HandlerTwice`, `OnErrorSkipped`, `FailedFlag` (tree): `_call` becomes the only place that runs error handlers. It wraps
  the old body, now `_invoke`, and passes any `AppCommandError` to `_dispatch_error`. That method already sets
  `command_failed` and calls `on_error` in a `finally`. It must also call a context menu's own handler. The dispatch has to
  stay inside `_call`: 12 existing tests call `_call` directly and expect the handlers to run.
- `OnErrorSkipped` (hybrids): in `Command.dispatch_error`, move the local handler inside the existing `try`. This also
  changes prefix commands, which have the same gap.
- `FailedFlag` (hybrids): set `interaction.command_failed` in the `finally` of `_invoke_with_namespace`.
- `DeleteNoise`: also catch `aiohttp.ClientError`, `OSError` and `asyncio.TimeoutError`.

There is no lock in `InteractionResponse`. The adapter already sends these requests one at a time, and 40060 tells
the loser. A lock would add a deadlock: a translator that answers the interaction inside `autocomplete()` would wait for
itself.

One side effect: a context menu's own error handler then also hears errors from `CommandTree.interaction_check`, as a
slash command's handler already does.

### What users can still lose

- **A message can appear twice.** If the reply to an accepted `ctx.send()` is lost and the adapter's retry gets 40060,
  `ctx.send()` sends a follow-up with the same content. It cannot tell whether the accepted response was its own. Losing
  the message would be the alternative. The buttons and `delete_after` belong to the second copy only. `LimitShownTwice`
  shows it; `TwiceOnlyAfterLostReply` proves that nothing but a lost reply causes it.
- **A message can be lost if Discord answers 10062.** A response is accepted, its reply is lost, and the bot answers
  again more than 3 seconds later. The model covers two possible answers. With 40060 the message goes out as a follow-up.
  With 10062 ("Unknown interaction") the library cannot tell this from an interaction that was never answered, so
  `ctx.send()` raises. `LimitLateUnknown` shows it. **Which one Discord sends has not been verified.**
- **`interaction.response.*` and `ctx.defer(ephemeral=True)` still raise after a lost reply**, although the response may be
  visible. They raise `InteractionResponded`, and `is_done()` is then true, so follow-ups work. The view and
  `delete_after` of a raw `send_message` are not set up in this case.
- **`is_done()` can be false right after a timeout**, although Discord accepted the response. Nobody has told the library
  yet. Code that calls `interaction.response` directly must catch `InteractionResponded`.
- **`ctx.send(ephemeral=True)` can become public** if it loses the race against a public defer. This is what already
  happens today when the defer comes first.

### Wrong fixes

Each of these fails in the model.

| Idea | Why not | Config |
| --- | --- | --- |
| Treat 40060 as success of the own request | With a second delivery of the event, a message is reported as sent that nobody ever sees | `MutantTrust40060` |
| Record the caller's own type on 40060 | The type can be wrong | `MutantGuessType` |
| Let `defer(ephemeral=True)` carry on too | The next "private" message can be public | `MutantDeferAlwaysOk` |
| Set `_response_type` before the request | `is_done()` is true too early, and follow-ups fail with 404 | `MutantNaiveClaim`, `MutantNaiveClaimFollowUp` |

## Depends on the webhook limiter

A deletion, or any follow-up, can wait forever if an earlier follow-up was cancelled while the webhook adapter slept
with its lock held. That is bug `LeakedLock` of the webhook rate limit model (branch `tla/webhook-ratelimit`,
`specs/webhook-ratelimit`), which owns the fix. **`DeleteEnds` and `EveryCallReturns` hold only with that fix.** The constant
`LimiterLeaks` switches the bug on: `LimiterLeakDelete` and `LimiterLeakCall` show both hangs. `repro.py` shows the hang in
the real library, and that it is gone once the lock is always released.

## Properties

| Property | In plain words |
| --- | --- |
| `DoneMeansAccepted` | If `is_done()` is true, Discord did accept a response. |
| `KnownIsRecorded` | Once Discord has said that a response was accepted, `is_done()` is true. |
| `RecordedTypeIsRight` | `InteractionResponse.type` is the accepted type or `None`, never a wrong one. |
| `RightException` | A caller that is refused because of another response gets `InteractionResponded`. |
| `SendNotLost` | `Context.send` never fails with 40060 or `InteractionResponded`. |
| `TypingNotRefused` | The same for `ctx.typing()`. |
| `DeferCarriesOn` | `ctx.defer()` never fails because of an answer it learned of during the call. |
| `DeferIsTrue` | When `ctx.defer()` returns, follow-ups work. When `ctx.defer(ephemeral=True)` returns, they are private. |
| `SuccessIsReal` | An initial response that reports success was accepted. |
| `TwiceOnlyAfterLostReply` | A message appears twice only if the reply to its first copy was lost. |
| `FollowUpAfterAccept` | No follow-up is sent before Discord accepted a response. |
| `HandlersRunOnce` | One error runs the command's handler and the global handler at most once each. |
| `GlobalHandlerHears` | If a command failed, the global handler was called. |
| `FlagIsRight` | `Interaction.command_failed` is true exactly if the command failed. |
| `DeleteIsQuiet` | A failed `delete_after` never becomes an unhandled exception. |
| `EveryCallReturns` | Liveness: every library call ends. |
| `CommandEnds`, `DeleteEnds` | Liveness: the command task and the deletion task end. |
| `UserGetsAnswer` | Liveness: after an accepted defer the user eventually gets a message, unless the error handler's own answer was hit by a fault or time ran out. |
| `UserGetsAnswerOrLate` | The same, but excusing an answer refused with 10062. |

Fairness: a task that can run eventually runs, and a request is eventually answered or fails. The model never forces a
fault, a timeout, the passing of time, or a call by the other task.

## Results

Every config gave the expected result. A failing run stops early, so its state count varies a little.

| Config | What it checks | Expected and observed | Distinct states | Time |
| --- | --- | --- | ---: | ---: |
| `InteractionResponse` | every bug fixed; slash and hybrid commands | no error | 390,252 | 03min 42s |
| `ContextMenu` | every bug fixed; context menus | no error | 89,005 | 38s |
| `DuplicateEvent` | every bug fixed; Discord delivers the event twice | no error | 194,560 | 01min 49s |
| `LateUnknown` | every bug fixed; Discord answers 10062 after 3 seconds | no error | 232,841 | 02min 12s |
| `AsWrittenCoverage` | nothing fixed; only types and termination are checked, so the whole state space is visited | no error | 222,711 | 01min 19s |
| `AsWritten` | nothing fixed (several properties fail; which one TLC meets first varies) | fails | 6,640 | 03s |
| `MissingLostAck` | all but `LostAck` | fails `KnownIsRecorded` | 4,192 | 01s |
| `MissingLostAckAnswer` | all but `LostAck` | fails `UserGetsAnswer` | 167,238 | 16s |
| `MissingRetryReported` | all but `RetryReported` | fails `DeferCarriesOn` | 5,955 | 01s |
| `MissingSendRoute` | all but `SendRoute` | fails `SendNotLost` | 5,488 | 01s |
| `MissingTypingRoute` | all but `TypingRoute` | fails `TypingNotRefused` | 4,445 | 01s |
| `MissingInFlight` | all but `InFlight` | fails `RightException` | 4,344 | 01s |
| `MissingHandlerTwice` | all but `HandlerTwice` | fails `HandlersRunOnce` | 21,074 | 02s |
| `MissingOnErrorSkipped` | all but `OnErrorSkipped` | fails `GlobalHandlerHears` | 3,627 | 01s |
| `MissingFailedFlag` | all but `FailedFlag` | fails `FlagIsRight` | 9,198 | 02s |
| `MissingFailedFlagMenu` | all but `FailedFlag` | fails `FlagIsRight` | 9,869 | 02s |
| `MissingDeleteNoise` | all but `DeleteNoise` | fails `DeleteIsQuiet` | 19,536 | 02s |
| `LimitShownTwice` | every bug fixed; a limit of the design | fails `NeverTwice` | 26,456 | 02s |
| `LimitLateUnknown` | every bug fixed; a limit of the design | fails `UserGetsAnswer` | 232,841 | 23s |
| `LimiterLeakDelete` | every bug fixed, but not the limiter's | fails `DeleteEnds` | 29,439 | 05s |
| `LimiterLeakCall` | every bug fixed, but not the limiter's | fails `EveryCallReturns` | 19,830 | 04s |
| `MutantTrust40060` | every bug fixed, plus a wrong idea | fails `SuccessIsReal` | 3,672 | 01s |
| `MutantDeferAlwaysOk` | every bug fixed, plus a wrong idea | fails `DeferIsTrue` | 5,524 | 01s |
| `MutantGuessType` | every bug fixed, plus a wrong idea | fails `RecordedTypeIsRight` | 4,442 | 02s |
| `MutantNaiveClaim` | every bug fixed, plus a wrong idea | fails `DoneMeansAccepted` | 2 | 01s |
| `MutantNaiveClaimFollowUp` | every bug fixed, plus a wrong idea | fails `FollowUpAfterAccept` | 302 | 01s |

## Running it

```
python run_all.py <path to tlc.py>                        # every config, compared with the expected result
python <path to tlc.py> -config MissingLostAck.cfg InteractionResponse.tla      # one config
../../.venv/Scripts/python repro/repro.py                 # the bugs, in this checkout
DISCORD_PY=<checkout with the patch> ../../.venv/Scripts/python repro/repro.py --fixed
```

`tlc.py` only wraps `java -cp tla2tools.jar tlc2.TLC`.

## Is the model big enough?

Every action is taken in each of the five configs that pass (`run_all.py` checks this with `-coverage 1`).

Each property fails in some config above, with these exceptions. `TwiceOnlyAfterLostReply` and `UserGetsAnswerOrLate` are
the weaker forms of `NeverTwice` and `UserGetsAnswer`, which do fail. `CommandEnds` was not seen to fail in this version.

The normal bounds are 2 tasks, 2 faults, 2 attempts per request, 2 calls in the command and 1 in the other task. Each bug
needs at most 2 tasks and 2 faults. With every bug fixed, slash commands only, larger bounds also give no error:

| Raised to | Distinct states |
| --- | ---: |
| 3 faults | 397,161 |
| 2 calls in the other task | 622,065 |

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
- A follow-up to a public defer is public, even if it asks to be ephemeral.
- The webhook limiter's `LeakedLock` is fixed (see above).
- Error handlers answer with `Context.send`, or by the pattern "follow up if `is_done()`, else respond, and follow up on
  `InteractionResponded`".

## Left out

- The adapter's other lock and rate limit bookkeeping, and the view store. They have their own models.
- Follow-up retries, message contents, attachments, and the `defer` types for components.
- Reading the sent message back with `original_response()` if a successful reply does not contain it.
- Group, cog and binding error handlers. They run in a row with the command's own handler and behave the same.
- Autocomplete errors: `_call` logs and drops them on purpose.
- A `delete_after` that is still pending when the client closes its HTTP session.
