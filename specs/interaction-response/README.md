# Answering a Discord interaction: respond once, then follow up

When a user runs a slash command or clicks a button, Discord sends the bot an *interaction*. The bot must answer it
with exactly one *initial response* within 3 seconds. Discord refuses a second one (HTTP 400, code 40060). After the
first is accepted, the bot may send *follow-ups* for 15 minutes. A common first answer is a *defer*: the user sees
"thinking…" until a message follows.

The library remembers whether the initial response is done in one field, `InteractionResponse._response_type`.
`is_done()` reads it. The field is checked before the request is sent and set after the reply arrives. Most of what
can go wrong here happens between those two moments. The rest is in the error handlers that run afterwards.

`InteractionResponse.tla` is a model of this in TLA+. TLC, its checker, tries every possible order of events.

The model found nine bugs in commit `6a4a72e4`. "As written" in this file, in the model and in config names means that commit.
The library now has the fixes for all of them.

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

The constant `Fixed` lists the bugs treated as fixed. Empty means the code as written, all nine means the library with
all fixes.

## Bugs

Commit `6a4a72e4` has these bugs, and line numbers are those of that commit. Line numbers without a file are in
`discord/interactions.py`; the other response methods repeat the same lines.

For each bug that is fixed, tests show it with the real library, see [Tests](#tests).

| Name | What happens | Where | Trigger | Property violated | Config |
| --- | --- | --- | --- | --- | --- |
| `LostAck` | Discord says "already acknowledged" (40060), but the library does not write it down. `is_done()` stays `False`, so every later answer is sent as an initial response and refused. After a defer the user sees "thinking…" and never gets a message. | `:900`, `:1093` | A timeout, a dropped connection or a retry hits a response that Discord had accepted | `KnownIsRecorded`, `UserGetsAnswer` | `MissingLostAck`, `MissingLostAckAnswer` |
| `RetryReported` | The reply to an accepted `ctx.defer()` is lost. The adapter sends it again and gets 40060. `defer()` raises and aborts a healthy command. | `context.py:848`; the retry is at `webhook/async_.py:217` | One 5xx reply at the wrong moment | `DeferCarriesOn` | `MissingRetryReported` |
| `SendRoute` | `Context.send` decides once between initial response and follow-up. If another response wins meanwhile, the message is lost and `send` raises. | `context.py:1138` | `ctx.send()` while another task sends or defers | `SendNotLost` | `MissingSendRoute` |
| `TypingRoute` | `ctx.typing()` means "defer unless already answered". If another task answers meanwhile, it raises and the `async with` body never runs. | `context.py:92` | Two tasks use `ctx.typing()`, or one sends | `TypingNotRefused` | `MissingTypingRoute` |
| `InFlight` | A second call does not notice that a first is under way. It raises `HTTPException` instead of the documented `InteractionResponded`. | `:892`, `:1085` | Two tasks respond at once, and a message wins | `RightException` | `MissingInFlight` |
| `HandlerTwice` | An error handler that raises an `AppCommandError`, usually by re-raising the one it got, runs a second time. The user sees the error message twice. The same happens to `CommandTree.on_error`. | `tree.py:1139`, `:1240`, `:1303` | `raise error` at the end of an error handler | `HandlersRunOnce` | `MissingHandlerTwice` |
| `OnErrorSkipped` | If the command's own error handler fails, the global handler (`CommandTree.on_error`, or `on_command_error` for hybrids) is never called. | `tree.py:1242`, `:1305`; `core.py:672` | The handler's own answer fails | `GlobalHandlerHears` | `MissingOnErrorSkipped` |
| `FailedFlag` | `Interaction.command_failed` stays `False` for a failed context menu command, and for a hybrid whose error handler raises. The error handlers of both read `False`, too. | `tree.py:1240`; `hybrid.py:540` | Any failing context menu; a hybrid's handler that fails or reads it | `FlagIsRight`, `HandlersSeeFlag` | `MissingFailedFlag`, `MissingFailedFlagMenu`, `MissingFailedFlagHandlers` |
| `DeleteNoise` | `delete_after` promises that a failed deletion is silently ignored. Only `HTTPException` is. Any other failure ends the task with an unhandled exception in the log. | `:1113`, `:1259`, `:1649`; `webhook/async_.py:976`; the same line in `message.py:1303` | The connection drops, a reply is not valid JSON, or `RateLimited` is raised (`max_ratelimit_timeout`) | `DeleteIsQuiet` | `MissingDeleteNoise` |

## Fixes

This section describes the library with all nine fixes.

**Existing code comes first.** An `except` clause that caught an error as written still catches it, and the fixes make no
private message public. There is one known exception, a second delivery combined with a lost reply (see below).

**40060 proves that a response was accepted, not whose.** So the library never reports success after 40060. `Context` can
go on with a follow-up instead, if two questions allow it.

*Could the accepted response be our own?* Only if this response object has evidence:

- another call on the same object was accepted, or
- a request of this object ended without a clear answer: a timeout, a dropped connection, an unreadable reply or a 5xx.

A definite refusal, such as 50035 for an invalid body, is no evidence. A 40060 without evidence means that someone else
answered, for example the handler of a second delivery of the same event. The second run then stops there, as it
always did.

*Could something private become public, or lose its place?* The first follow-up after a defer has the defer's visibility.
So `Context` goes on only if the call is public and the accepted response is not a private defer and cannot be one.

- `LostAck`: a new method, `_respond`, sends every initial response. It notes a request that ended without a clear answer
  in `_unclear`. A later 40060 then sets `_acknowledged`. Only `Context` asks for it. `is_done()` and `type` stay as they
  were. If the adapter retries inside one call, only the adapter knows of the first attempt. It passes that on with
  an attribute of the exception, `HTTPException._unclear`. This takes a few lines in `AsyncWebhookAdapter.request` and one
  attribute in `errors.py`. **Code that uses `interaction.response` directly still has this bug**, see
  [below](#why-not-for-all-code).
- `InFlight`: `_respond` raises `InteractionResponded` for 40060 if a *message* of the same object, or another response
  that is not a defer, was accepted. Code answers that exception with a follow-up, and only here the follow-up surely has
  the visibility that it asks for. After a defer, and for a private defer that lost, the `HTTPException` stays, see
  [below](#why-not-for-all-code).
- `SendRoute`: `Context.send` catches the refusal and, if both answers above allow it, sends a follow-up. It rewinds
  the files first, because the refused request has read them. The model has no files.
- `TypingRoute` and `RetryReported`: `Context.typing` and `Context.defer` return under the same conditions. Follow-ups work
  then, and that is all a public defer is for. `Context.defer` still raises `InteractionResponded` if the interaction is
  known to be answered before the call, as documented.
- `HandlerTwice`: the task that runs `_call` passes an `AppCommandError` to `_dispatch_error` only if
  `Interaction.command_failed` is still false. If it is true, the handlers have run already.
- `OnErrorSkipped`: `_call` and `_call_context_menu` run the global handler after the command's own one returned or raised an
  `Exception`. They don't if the task was cancelled: a handler that starts then would delay the shutdown of the bot. In
  `Command.dispatch_error`, the global handler is an event with a task of its own, so a `finally` is enough. This one also
  changes prefix commands, which had the same gap.
- An `AppCommandError` that a context menu's own handler raises goes to `CommandTree.on_error` instead of the original
  error, and ends there, as it always did. For slash commands, `CommandTree.on_error` gets the original error, and the new
  one stays with the task. asyncio logs it, as it always did.
- `FailedFlag`: `command_failed` is set in `_call_context_menu`, in the `finally` of `_invoke_with_namespace`, and in
  `Command.dispatch_error` before the handlers run.
- `DeleteNoise`: `except Exception` instead of `except HTTPException` in the five deletion tasks.

`HandlerTwice` and `OnErrorSkipped` belong together. With only the first, a handler that raises the error again would keep
`CommandTree.on_error` from running. With only the second, `CommandTree.on_error` would run twice for it. `HandlerTwice` also
needs `FailedFlag` for context menus.

A context menu's own handler still hears only failures of the menu itself. An error raised by
`CommandTree.interaction_check` goes to `CommandTree.on_error` alone, as it always did.

There is no lock in `InteractionResponse`. The adapter already sends these requests one at a time, and 40060 tells
the loser. A lock would add a deadlock: a translator that answers the interaction inside `autocomplete()` would wait for
itself.

### The exception

The `InteractionResponded` of `InFlight` is also an `HTTPException`. Its class, `_InteractionRespondedHTTPException`, is
private and derives from both, so either `except` clause catches it, in either order. It has `status`, `code`, `text` and
`response` of the refusal, and `interaction`. It can be copied, and pickled if its attributes can. The documentation of
`InteractionResponded` says when it is an `HTTPException`.

An `InteractionResponded` that is raised before any request is as plain as ever. Errors other than 40060 keep their
class, so `except NotFound` still catches 10062.

### Why not for all code

Two fixes could go further, but don't:

- `is_done()` could become true once a refusal proved that a lost response was accepted.
- `InteractionResponded` could also be raised by a response that loses to a *defer* of the same object.

Both would make existing user code follow up where it always got an error. After a defer, the first follow-up has the defer's
visibility: a private one is public after a public defer, and a public one uses up the private place of a private defer. So
messages would become public that were not (`MutantDoneWhenLost`, `MutantRespondedAfterDefer`).

This is not a new kind of leak. The same user code publishes the same messages anyway, also as written, whenever the reply
is *not* lost, and whenever the defer is known before the call instead of during it. The fixes keep those cases as they are
because a change of the library should not publish anything that it did not publish before. The price is that code on
`interaction.response` still loses its answer in these cases.

`patterns.py`, see below, has 86 cases for the first idea and 56 for the second in which user code would newly publish
something. In every one, the same code already publishes it in the run without the fault or the race.

### Common user code, before and after

"Before" is the code as written, and "after" is the library with all fixes. "Message" stands for `response.send_message`,
and `response.edit_message` and `response.send_modal` behave the same. "Loses" stands for a 40060 because another response
was accepted.

| User code | Loses to a message of another task | Loses to a defer of another task | After its own lost reply | In a second delivery |
| --- | --- | --- | --- | --- |
| `if is_done(): followup`, `else:` message | the error is also an `InteractionResponded` | same | same | same: stops with 40060 |
| message, `except InteractionResponded:` followup | before: stops with 40060. After: the follow-up is sent | same: stops with 40060 | same: stops with 40060 | same: stops with 40060 |
| message, `except HTTPException:` followup | same: follows up | same: follows up | same: follows up | same: follows up |
| both clauses, `InteractionResponded` first | same messages; the first clause runs, not the second | same: second clause | same: second clause | same: second clause |
| both clauses, `HTTPException` first | same | same | same | same |
| message, `except NotFound: pass` | same for 10062 | same for 10062 | same | same |
| defer, `except InteractionResponded: pass`, followup | public: goes on. Private: same, stops | same: stops | same: stops | same: stops |
| defer, `except HTTPException: pass`, followup | same | same | same | same |
| `ctx.send()` | before: raises. After: the message is sent | the same, unless the defer is private | the same, unless the lost one was a private defer | same: raises |
| `ctx.defer()`, `ctx.send()` | as above | as above | as above | same: raises |
| `ctx.send(ephemeral=True)`, `ctx.defer(ephemeral=True)` | same: raises, for `send` also an `InteractionResponded` | same: raises | same: raises | same: raises |

`patterns.py` compares two checkouts. It runs common patterns of user code, public and private, in 9 situations: races, lost
replies, and a second delivery. It covers slash commands, components, modals and autocomplete, and every first response
that they allow, such as messages, edits, modals, and defers with and without "thinking". That gives 6,066 cases. With all
fixes, no case breaks the two promises above, except 6 that are the known exception. 5,775 cases do not change at all.

### What users would notice

- Public `Context.send`, `Context.defer` and `Context.typing` succeed in the cases listed under bugs.
- A response that loses to a message of another task raises an error that is also an `InteractionResponded`. An
  `except InteractionResponded` clause that comes before `except HTTPException` now runs instead of it.
- `CommandTree.on_error` runs in cases where it was skipped, and once where it ran twice. The same goes for the command's
  own handler, which does not run again if it raises the error again.
- `on_command_error` also runs, with the original error, if the command's own error handler raises. This holds for prefix
  commands as well as hybrid ones.
- `Interaction.command_failed` is true for failed context menu commands.
- Failed `delete_after` deletions no longer appear in the log, whatever the error.

### What users can still lose

- **A message can appear twice.** If the reply to an accepted `ctx.send()` is lost and the adapter's retry gets 40060,
  `ctx.send()` sends a follow-up with the same content. It cannot tell whether the accepted response was its own. Losing
  the message would be the alternative. The buttons and `delete_after` belong to the second copy only
  (`LimitShownTwice`).
- **A second delivery can still answer** if one of its own requests ended without a clear answer. It may then believe
  that the accepted response is its own (`LimitDuplicateAfterFault`). A timeout while the request still waited for the
  adapter's lock or for the rate limit counts as unclear too, although nothing was sent.
- **A second delivery can use up a private follow-up.** This is the same case with a private defer: the first delivery
  defers privately, and the second one's public `ctx.send()` gets no clear answer at first. Its follow-up takes the private
  place, and the first delivery's next message is public unless it asks to be private itself
  (`LimitDuplicateTakesPrivate`). It is the one known way in which the fixes can make a private message public. It needs
  a double delivery and a lost reply at once. Closing it would mean never to follow up on a lost reply, which is what
  `LostAck` is about.
- **A private answer is held back when in doubt.** `ctx.send(ephemeral=True)` still raises if it is refused, also in an
  error handler. So does a public one that loses to a private defer, or that comes after a private defer with a lost
  reply. The user may keep seeing "thinking…", as before (`LimitPrivateAnswerHeldBack`).
- **Code that uses `interaction.response` directly still loses its answer** after a lost reply, as before. `is_done()` stays
  false, and every later response gets 40060 (`LimitUserCodeAnswerLost`). `interaction.followup.send` would work.
- **A message can be lost if Discord answers 10062.** A response is accepted, its reply is lost, and the bot answers
  again more than 3 seconds later. The model covers two possible answers. With 40060 the message goes out as a follow-up.
  With 10062 ("Unknown interaction") the library cannot tell this from an interaction that was never answered, so
  `ctx.send()` raises. `LimitLateUnknown` shows it. **Which one Discord sends has not been verified.**

These privacy problems are older than the fixes, which do not change them. `LimitNeverPublic` shows that they need no fault:

- `ctx.send(ephemeral=True)` after a known public defer is public.
- A public `ctx.send()` after a known private defer uses up the private follow-up. The next message is public unless it
  asks to be private itself.
- Code that follows up on every `HTTPException` can do both, also in a second delivery.
- `ctx.send(ephemeral=True)` more than 15 minutes after the interaction is an ordinary, public channel message.

### Wrong fixes

Each of these fails in the model.

| Idea | Why not | Config |
| --- | --- | --- |
| Treat 40060 as success of the own request | With a second delivery of the event, a message is reported as sent that nobody ever sees | `MutantTrust40060` |
| Follow up after every 40060 | A second delivery answers again, and its command body runs again | `MutantAlwaysOurs` |
| Count a definite refusal as evidence | The same, after an invalid first request | `MutantRefusalIsDoubt` |
| Raise `InteractionResponded` for every 40060 | Code that follows up on it answers a second delivery, and can publish the private text | `MutantAlwaysResponded`, `MutantAlwaysRespondedPrivate` |
| Raise it whenever another call on the object was accepted | A private follow-up on it is public after a public defer, and a public one uses up a private defer | `MutantRespondedAfterDefer` |
| Let `is_done()` become true after a lost reply | The same, for code that asks `is_done()` | `MutantDoneWhenLost` |
| Record the caller's own type on 40060 | The type can be wrong | `MutantGuessType` |
| Let private calls go on too | The message can be public | `MutantPrivateCarriesOn`, `MutantDeferIsTrue` |
| Let public calls go on after a private defer | They use up its private follow-up, and the private message becomes public | `MutantEatsPrivateDefer` |
| Run a context menu's handler from `_dispatch_error` | It hears errors of `interaction_check` and can answer before the tree does | `MutantMenuHearsChecks` |
| Set `_response_type` before the request | `is_done()` is true too early, and follow-ups fail with 404 | `MutantNaiveClaim`, `MutantNaiveClaimFollowUp` |

## Depends on the webhook limiter

Every response goes through `AsyncWebhookAdapter.request`. As written, when a reply said that the rate limit was used up, the
adapter slept before it returned, with its lock held. A cancel in that sleep had two effects:

- The lock was never released. A deletion, a follow-up or the whole command then waited forever. This is bug `LeakedLock`
  of the webhook rate limit model (`specs/webhook-ratelimit`).
- The reply was read, but the response object never saw it. The acknowledgment was lost.

**`DeleteEnds`, `EveryCallReturns`, `CommandEnds` and `KnownIsRecorded` hold only with the fix of that model**, which the
library has. It returns the reply at once, and remembers when the limit resets. The next request to the same webhook waits
for that time before it is sent. The constant `Limiter` selects one of them: `asis` or `fixed`. `LimiterDelete`,
`LimiterCall`, `LimiterCommand` and `LimiterForgets` show the four failures of the old one.

The wait of the fixed limiter is not a step of its own here. Discord has not seen the waiting request, so it is in the state
`post`, or `follow` for a follow-up. A cancel there is covered: in `post` it may leave a request that never arrives.

With that fix, nothing suspends between reading the reply and recording it. `suspensions.py` counts suspensions with a real
aiohttp client and server on this machine (aiohttp 3.14.5), for both statuses, with and without an upload, with and without a
used-up limit, and with a server that answers before the upload ends. There is none.

## Tests

- `tests/test_interaction_responses.py` tests each fix with a real `Bot`. Discord and the clock are fake
  (`tests/fakes`), so faults and timeouts happen exactly where a test wants them. Its sections are named after the bugs.
  Tests marked "Guard" also pass without the fixes: they keep what the fixes must not change.
- `tests/test_interaction_end_to_end.py` logs a `Bot` in to the same fake Discord on 127.0.0.1, which refuses second
  responses, drops connections and delivers events twice.

An error in the background, which the bot, asyncio or the fake server only logs, fails a test unless the test expects it.
The tests also cover what the model leaves out: files and cancelled error handlers.

## Properties

| Property | In plain words |
| --- | --- |
| `DoneMeansAccepted` | If `is_done()` is true or `_acknowledged` is set, Discord did accept a response. |
| `KnownIsRecorded` | Once Discord has said that a response of this object was accepted, the object knows it: the type or `_acknowledged` is set. |
| `RecordedTypeIsRight` | `InteractionResponse.type` is the accepted type or `None`, never a wrong one. |
| `RightException` | A 40060 raises `InteractionResponded` exactly if a response of the same object was accepted that is not a defer, and the refused one is not a private defer. Otherwise it stays an `HTTPException`. |
| `SendNotLost` | A public `Context.send` never fails with 40060 or `InteractionResponded` if this object's own response was accepted, unless that was a private defer or the object cannot rule it out. |
| `TypingNotRefused` | The same for `ctx.typing()`. |
| `DeferCarriesOn` | The same for `ctx.defer()`, for a response it learned of during the call. |
| `DeferIsTrue` | When `ctx.defer()` returns, follow-ups work. When `ctx.defer(ephemeral=True)` returns, they are private. |
| `FallbackKeepsPrivate` | When a call goes on after a refusal and would not as written, it never makes a private message public, and never uses up the private follow-up that another task was promised. This covers `Context` and user code that catches `InteractionResponded`. Excepted is a second delivery with a request that got no clear answer. |
| `DuplicateStaysSilent` | An object whose requests all got clear answers never goes on after another object's response, unless user code does so as written, too. |
| `SuccessIsReal` | An initial response that reports success was accepted. |
| `TwiceOnlyAfterLostReply` | One `send` call shows its message twice only if the reply to its first copy was lost. It says nothing about two deliveries; `DuplicateStaysSilent` does. |
| `FollowUpAfterAccept` | No follow-up is sent before Discord accepted a response. |
| `HandlersRunOnce` | One error runs the command's handler and the global handler at most once each. |
| `MenuHandlerHearsMenu` | A context menu's own handler never hears an error of `interaction_check`. |
| `GlobalHandlerHears` | If a command failed, the global handler was called. |
| `FlagIsRight` | At the end, `Interaction.command_failed` is true exactly if the command failed. |
| `HandlersSeeFlag` | It is true already when the first error handler starts, so every handler can read it. |
| `DeleteIsQuiet` | A failed `delete_after` never becomes an unhandled exception. |
| `EveryCallReturns` | Liveness: every library call ends. |
| `CommandEnds`, `DeleteEnds` | Liveness: the command task and the deletion task end. |
| `UserGetsAnswer` | Liveness: after an accepted defer the user eventually gets a message, unless the error handler's own answer was hit by a fault or held back for privacy, was refused to user code as before, or time ran out. After `interaction_check` refused a context menu, only `CommandTree.on_error` can answer; that answer is not modeled. |
| `UserGetsAnswerOrLate` | The same, but excusing an answer refused with 10062. |

Fairness: a task that can run eventually runs, and a request is eventually answered or fails. The model never forces a
fault, a timeout, the passing of time, or a call by the other task.

## Results

Every config gives the expected result with TLC 1.8.0. A failing run stops early, so its state count varies. The times are from
several configs running at once.

| Config | What it checks | Expected and observed | Distinct states | Time |
| --- | --- | --- | ---: | ---: |
| `InteractionResponse` | every bug fixed; slash and hybrid commands | no error | 425,701 | 03min 34s |
| `Privacy` | every bug fixed; private and public calls; hybrid commands | no error | 509,931 | 03min 53s |
| `ContextMenu` | every bug fixed; context menus | no error | 67,712 | 22s |
| `DuplicateEvent` | every bug fixed; Discord delivers the event twice; hybrid commands | no error | 209,363 | 01min 22s |
| `LateUnknown` | every bug fixed; Discord answers 10062 after 3 seconds | no error | 260,776 | 02min 14s |
| `UserCode` | every bug fixed; user code that catches errors and follows up; safety only | no error | 1,991,525 | 50s |
| `DuplicateEveryCall` | every bug fixed; the event is delivered twice; public and private calls, all kinds of command; safety only | no error | 1,383,719 | 36s |
| `DuplicateUserCode` | every bug fixed; the event is delivered twice; user code that catches errors and follows up; safety only | no error | 2,064,234 | 54s |
| `LimiterToday` | every bug fixed, but not the limiter's; safety without `KnownIsRecorded` | no error | 294,070 | 10s |
| `AsWrittenCoverage` | nothing fixed; only types and termination are checked, so the whole state space is visited | no error | 226,473 | 01min 30s |
| `AsWrittenKeeps` | nothing fixed; the three properties that the code as written has and the fixes must keep | no error | 790,684 | 17s |
| `AsWrittenUserCode` | nothing fixed; the two rules for going on after a refusal, with user code, one and two deliveries | no error | 1,927,597 | 38s |
| `AsWritten` | nothing fixed (several properties fail; which one TLC meets first varies) | fails | 2,969 | 04s |
| `MissingLostAck` | all but `LostAck` | fails `KnownIsRecorded` | 4,090 | 04s |
| `MissingLostAckAnswer` | all but `LostAck` | fails `UserGetsAnswer` | 183,134 | 38s |
| `MissingRetryReported` | all but `RetryReported` | fails `DeferCarriesOn` | 3,854 | 03s |
| `MissingSendRoute` | all but `SendRoute` | fails `SendNotLost` | 4,502 | 03s |
| `MissingTypingRoute` | all but `TypingRoute` | fails `TypingNotRefused` | 4,298 | 03s |
| `MissingInFlight` | all but `InFlight` | fails `RightException` | 12,144 | 05s |
| `MissingHandlerTwice` | all but `HandlerTwice` | fails `HandlersRunOnce` | 16,178 | 05s |
| `MissingOnErrorSkipped` | all but `OnErrorSkipped` | fails `GlobalHandlerHears` | 3,935 | 05s |
| `MissingFailedFlag` | all but `FailedFlag` | fails `FlagIsRight` | 9,706 | 04s |
| `MissingFailedFlagMenu` | all but `FailedFlag` | fails `FlagIsRight` | 9,619 | 05s |
| `MissingFailedFlagHandlers` | all but `FailedFlag` | fails `HandlersSeeFlag` | 44 | 03s |
| `MissingDeleteNoise` | all but `DeleteNoise` | fails `DeleteIsQuiet` | 16,304 | 04s |
| `LimitUserCodeAnswerLost` | every bug fixed; a limit of the design | fails `UserGetsAnswerAnyway` | 68,691 | 18s |
| `LimitShownTwice` | every bug fixed; a limit of the design | fails `NeverTwice` | 11,186 | 04s |
| `LimitLateUnknown` | every bug fixed; a limit of the design | fails `UserGetsAnswer` | 260,776 | 58s |
| `LimitNeverPublic` | every bug fixed; a limit of the design | fails `NeverPublic` | 778 | 04s |
| `LimitDuplicateAfterFault` | every bug fixed; a limit of the design | fails `OneAnswerPerEvent` | 11,771 | 05s |
| `LimitDuplicateTakesPrivate` | every bug fixed; a limit of the design | fails `FallbackNeverPublic` | 131,240 | 13s |
| `LimitPrivateAnswerHeldBack` | every bug fixed; a limit of the design | fails `UserGetsAnswerAnyway` | 164,953 | 40s |
| `LimiterDelete` | every bug fixed, but not the limiter's | fails `DeleteEnds` | 36,725 | 14s |
| `LimiterCall` | every bug fixed, but not the limiter's | fails `EveryCallReturns` | 4,761 | 06s |
| `LimiterCommand` | every bug fixed, but not the limiter's | fails `CommandEnds` | 8,039 | 07s |
| `LimiterForgets` | every bug fixed, but not the limiter's | fails `KnownIsRecorded` | 121 | 03s |
| `MutantTrust40060` | every bug fixed, plus a wrong idea | fails `SuccessIsReal` | 3,732 | 03s |
| `MutantAlwaysOurs` | every bug fixed, plus a wrong idea | fails `DuplicateStaysSilent` | 3,837 | 04s |
| `MutantRefusalIsDoubt` | every bug fixed, plus a wrong idea | fails `DuplicateStaysSilent` | 82,484 | 07s |
| `MutantPrivateCarriesOn` | every bug fixed, plus a wrong idea | fails `FallbackKeepsPrivate` | 31,867 | 05s |
| `MutantEatsPrivateDefer` | every bug fixed, plus a wrong idea | fails `FallbackKeepsPrivate` | 63,591 | 06s |
| `MutantAlwaysResponded` | every bug fixed, plus a wrong idea | fails `DuplicateStaysSilent` | 2,150 | 02s |
| `MutantAlwaysRespondedPrivate` | every bug fixed, plus a wrong idea | fails `FallbackKeepsPrivate` | 12,024 | 04s |
| `MutantRespondedAfterDefer` | every bug fixed, plus a wrong idea | fails `FallbackKeepsPrivate` | 15,131 | 04s |
| `MutantDoneWhenLost` | every bug fixed, plus a wrong idea | fails `FallbackKeepsPrivate` | 88,759 | 06s |
| `MutantDeferIsTrue` | every bug fixed, plus a wrong idea | fails `DeferIsTrue` | 5,052 | 02s |
| `MutantMenuHearsChecks` | every bug fixed, plus a wrong idea | fails `MenuHandlerHearsMenu` | 204 | 02s |
| `MutantGuessType` | every bug fixed, plus a wrong idea | fails `RecordedTypeIsRight` | 4,235 | 03s |
| `MutantNaiveClaim` | every bug fixed, plus a wrong idea | fails `DoneMeansAccepted` | 2 | 01s |
| `MutantNaiveClaimFollowUp` | every bug fixed, plus a wrong idea | fails `FollowUpAfterAccept` | 303 | 02s |

## Running it

```
cd specs/interaction-response
java -cp tla2tools.jar tlc2.TLC -config MissingLostAck.cfg InteractionResponse.tla      # one config
python run_all.py "java -cp tla2tools.jar tlc2.TLC"                       # every config, compared with the expected result
python patterns.py <checkout of 6a4a72e4> <this checkout>                 # user code, before and after
PYTHONPATH=<this checkout> python suspensions.py
cd <this checkout>
python -m pytest tests/test_interaction_responses.py tests/test_interaction_end_to_end.py
```

`run_all.py` works with TLC 1.7.4 and 1.8.0. Version 1.8.0 names a violated liveness property. Version 1.7.4 only prints
"Temporal properties were violated", which `run_all.py` accepts only if the config checks a single liveness property and it is
the expected one.

## Is the model big enough?

`run_all.py` reports with `-coverage 1` which actions TLC never took in a config that passes. Each action is taken in some
passing config. `Sleep` and `LimitOver` exist only with the old limiter, in `LimiterToday`. `CheckRaise` does not apply to
hybrid commands, so `Privacy` and `DuplicateEvent` never take it.

Each property fails in some config above, with two exceptions. `TwiceOnlyAfterLostReply` and `UserGetsAnswerOrLate` are
the weaker forms of `NeverTwice` and `UserGetsAnswer`, which do fail. `TypeOK` only checks the model itself.

The normal bounds are 2 tasks, 2 faults, 2 attempts per request, 2 calls in the command and 1 in the other task. Each bug
needs at most 2 tasks and 2 faults. With every bug fixed, larger bounds also give no error:

| Raised to | Distinct states |
| --- | ---: |
| 2 calls in the other task, 1 fault; user code, slash commands (safety only) | 1,706,260 |
| 3 faults; user code, slash commands (safety only) | 4,242,154 |
| 3 faults; slash commands | 432,231 |
| 2 calls in the other task; slash commands | 711,867 |
| 2 calls in the other task; private calls, hybrid commands (safety only) | 1,685,697 |
| 3 faults; private calls, hybrid commands (safety only) | 1,014,410 |
| 3 calls in the command; all calls, slash commands (safety only) | 651,833 |
| 3 attempts and 3 faults; slash commands (safety only) | 473,013 |
| 3 faults; the event is delivered twice, private calls (safety only) | 705,155 |

More than two tasks were not tried. The adapter sends one request at a time per interaction, so a third task can only
wait like the second.

## Looked like bugs, but aren't

- **The `delete_after` task has no reference in the library.** Python may collect such a task. Here the event loop holds
  the timer or the socket it waits for, so it survives. A test checks this with forced collections.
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
- Nobody cancels the command's task itself. The faults in the model are timeouts around a single call.
- Error handlers of slash commands and context menus answer through `interaction.response`, and follow up on
  `InteractionResponded` or on `HTTPException`. Those of hybrid commands use `Context.send`.
- Nobody sets `Interaction.command_failed` before an error is raised. If `interaction_check` did both, the
  handlers would be skipped.

## Left out

- The adapter's other lock and rate limit bookkeeping, and the view store. They have their own models.
- Follow-up retries, message contents, attachments, and the `defer` types for components.
- Reading the sent message back with `original_response()` if a successful reply does not contain it.
- Group, cog and binding error handlers. They run in a row with the command's own handler and behave the same.
- Autocomplete errors: `_call` logs and drops them on purpose.
- A `delete_after` that is still pending when the client closes its HTTP session.
