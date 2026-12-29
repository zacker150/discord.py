# Answering a Discord interaction: respond once, then follow up

When a user runs a slash command or clicks a button, Discord sends the bot an *interaction*. The bot must answer it
with exactly one *initial response* within 3 seconds. Discord refuses a second one (HTTP 400, code 40060). After the
first is accepted, the bot may send *follow-ups* for 15 minutes. A common first answer is a *defer*: the user sees
"thinking…" until a message follows.

The library remembers whether the initial response is done in one field, `InteractionResponse._response_type`.
`is_done()` reads it. The field is checked before the request is sent and set after the reply arrives. Everything that
goes wrong here happens between those two moments, or in the error handlers that run afterwards.

`InteractionResponse.tla` is a model of this in TLA+. TLC, its checker, tries every possible order of events.

## What is modeled

| Part | Code |
| --- | --- |
| Discord: accepts one initial response, refuses the rest, 3 s and 15 min limits | the outside world |
| `_response_type`: check, request, set | `InteractionResponse.defer`, `send_message`, `edit_message`, `send_modal`, `autocomplete`, `launch_activity`, `pong` in `discord/interactions.py` (all have the same shape) |
| Choosing between initial response, follow-up and channel message | `Context.send`, `DeferTyping.do_defer`, `Context.defer` in `discord/ext/commands/context.py` |
| Retries after a 5xx or a reset connection | `AsyncWebhookAdapter.request` in `discord/webhook/async_.py`, reduced to "one request at a time, may retry" |
| Error handlers and who calls them | `CommandTree._from_interaction`, `_call`, `_dispatch_error` in `discord/app_commands/tree.py`; `HybridAppCommand._invoke_with_namespace` in `hybrid.py`; `Command.dispatch_error` in `ext/commands/core.py` |
| The `delete_after` background task | `inner_call` in `send_message`, `edit_message`, `InteractionMessage.delete` |

Two tasks use one interaction: the command, and a helper task it started (for example one that defers automatically).
A request can fail before Discord sees it, or after Discord accepted it. A timeout can cancel a call wherever it waits.
A cancelled request that was already on the wire can still reach Discord later.

The constant `Fixed` lists the bugs treated as fixed. Empty means the code as written.

## Bugs

All are reproduced against the real library by `repro/repro.py`. Only the network and the clock are fake.

| Name | What happens | Where | Trigger | Property violated | Config |
| --- | --- | --- | --- | --- | --- |
| `LostAck` | Discord says "already acknowledged" (40060), but the library does not write it down. `is_done()` stays `False`, so every later answer is sent as an initial response and refused. After a defer the user sees "thinking…" and never gets a message. | `interactions.py:900`, `:1093`, and the same line in the other methods | A timeout, a dropped connection or a retry hits a response that Discord had accepted | `KnownIsRecorded`, `UserGetsAnswer` | `MissingLostAck`, `MissingLostAckLiveness` |
| `RetryReported` | The reply to an accepted response is lost. The adapter sends it again and gets 40060. The call raises, although it worked. `await ctx.defer()` then aborts a healthy command. | `interactions.py:892`, `:1085`; the retry is at `webhook/async_.py:217` | One 5xx reply or connection reset at the wrong moment | `SuccessNotDenied` | `MissingRetryReported` |
| `SendRoute` | `Context.send` decides once between initial response and follow-up. If another task's response wins meanwhile, the message is lost and `send` raises. | `context.py:1138` | `ctx.send()` while another task sends or defers | `SendNotLost` | `MissingSendRoute` |
| `TypingRoute` | `ctx.typing()` means "defer unless already answered". If another task answers meanwhile, it raises and the `async with` body never runs. | `context.py:92` | Two tasks use `ctx.typing()`, or one sends | `TypingNotRefused` | `MissingTypingRoute` |
| `InFlight` | A second call does not notice that a first is under way. It sends a request that must fail, and raises `HTTPException` instead of the documented `InteractionResponded`. | `interactions.py:869`, `:1056`, and the same check in the other methods | Two tasks respond at once | `NoNeedlessRequest` | `MissingInFlight` |
| `HandlerTwice` | An error handler that raises an `AppCommandError`, usually by re-raising the one it got, runs a second time. The user sees the error message twice. The same happens to `CommandTree.on_error`. | `tree.py:1139`, `:1303` | `raise error` at the end of an error handler | `HandlersRunOnce` | `MissingHandlerTwice` |
| `OnErrorSkipped` | If the command's own error handler fails, the global handler (`CommandTree.on_error`, or `on_command_error` for hybrids) is never called. `_dispatch_error` in the same file does call it, with `finally`. | `tree.py:1305`, `:1242`; `core.py:672` | The handler's own answer fails | `GlobalHandlerHears` | `MissingOnErrorSkipped` |
| `DeleteNoise` | `delete_after` promises that a failed deletion is silently ignored. Only `HTTPException` is. A dropped connection ends the task with an unhandled exception in the log. | `interactions.py:1113`, `:1259`, `:1649` | The connection drops during the deletion | `DeleteIsQuiet` | `MissingDeleteNoise` |

### Smallest fixes

The model describes exactly these. They are not implemented yet.

- `InFlight`: an `asyncio.Lock` in `InteractionResponse`, held from the check until `_response_type` is set.
- `LostAck`: when a call raises without a known outcome, keep its type in a new field `_unconfirmed` (the first one
  wins). On 40060, set `_response_type` to `_unconfirmed` or the call's own type, and raise `InteractionResponded`.
- `RetryReported`: on 40060 with `_unconfirmed` empty, treat the call as successful. The lock and the empty field prove
  that the accepted response is this call's own. The reply has no message in it, so `Context.send` reads the message
  back with `original_response()`, as it already does. `send_message` needs the same for the ID it stores the view under.
  This fix needs `InFlight` and `LostAck`.
- `SendRoute`: `Context.send` catches `InteractionResponded` and sends a follow-up.
- `TypingRoute`: `DeferTyping.do_defer` ignores `InteractionResponded`.
- `HandlerTwice`: the wrapper in `_from_interaction` must not dispatch an error whose handlers already ran.
- `OnErrorSkipped`: `try: … finally: await self.on_error(…)` in `_call` and `_call_context_menu`; in
  `Command.dispatch_error`, move the local handler inside the existing `try`.
  Handling errors only in the wrapper, through `_dispatch_error`, fixes this and `HandlerTwice` together. That method
  must then also call a context menu's own handler.
- `DeleteNoise`: also catch `aiohttp.ClientError`, `OSError` and `asyncio.TimeoutError`.

### Two obvious fixes that are wrong

- Setting `_response_type` before the request (`MutantNaiveClaim`). `is_done()` is then true before Discord accepted
  anything. A follow-up in that window fails with 404, and if the request fails nothing can answer any more.
- Treating every 40060 as success (`MutantTrustEvery40060`). A message is reported as sent, but Discord accepted
  an earlier, different response.

## Properties

| Property | In plain words |
| --- | --- |
| `DoneMeansAccepted` | If `is_done()` is true, Discord did accept a response. |
| `KnownIsRecorded` | Once Discord has said that a response was accepted, `is_done()` is true. |
| `RecordedTypeIsRight` | `InteractionResponse.type` is the type Discord accepted. |
| `NoNeedlessRequest` | No initial response is sent when the library already knows one was accepted. |
| `RightException` | A late caller gets `InteractionResponded`, never a bare 40060 error. |
| `SendNotLost` | `Context.send` never fails because the interaction was already answered. |
| `TypingNotRefused` | The same for `ctx.typing()`. |
| `SuccessNotDenied` | A call whose response was accepted does not report that it was refused, and does not show its message twice. |
| `SuccessIsReal` | A call that reports success had its own response accepted. |
| `FollowUpAfterAccept` | No follow-up is sent before Discord accepted a response. |
| `HandlersRunOnce` | One error runs the command's handler and the global handler at most once each. |
| `GlobalHandlerHears` | If a command failed, the global handler was called. |
| `DeleteIsQuiet` | A failed `delete_after` never becomes an unhandled exception. |
| `EveryCallReturns` | Liveness: every library call ends. Nobody waits forever for the lock. |
| `CommandEnds`, `DeleteEnds` | Liveness: the command task and the deletion task end. |
| `UserGetsAnswer` | Liveness: after an accepted defer the user eventually gets a message, unless the error handler's own answer was hit by a fault or time ran out. |

Fairness: a task that can run eventually runs, and a request is eventually answered or fails. The model never forces a
fault, a timeout, the passing of time, or a call by the helper task.

## Results

Every config gave the expected result. A failing run stops early, so its state count varies a little.

| Config | Fixed | Expected and observed | Distinct states | Time |
| --- | --- | --- | ---: | ---: |
| `InteractionResponse` | every bug fixed | no error | 224,804 | 02min 01s |
| `MissingInFlight` | all but `InFlight` | fails `NoNeedlessRequest` | 4,498 | 02s |
| `MissingSendRoute` | all but `SendRoute` | fails `SendNotLost` | 4,851 | 02s |
| `MissingTypingRoute` | all but `TypingRoute` | fails `TypingNotRefused` | 4,792 | 02s |
| `MissingLostAck` | all but `LostAck` | fails `KnownIsRecorded` | 13,408 | 03s |
| `MissingLostAckLiveness` | all but `LostAck` | fails `UserGetsAnswer` | 215,863 | 31s |
| `MissingRetryReported` | all but `RetryReported` | fails `SuccessNotDenied` | 13,436 | 03s |
| `MissingHandlerTwice` | all but `HandlerTwice` | fails `HandlersRunOnce` | 30,787 | 03s |
| `MissingOnErrorSkipped` | all but `OnErrorSkipped` | fails `GlobalHandlerHears` | 4,391 | 02s |
| `MissingDeleteNoise` | all but `DeleteNoise` | fails `DeleteIsQuiet` | 22,271 | 03s |
| `AsWritten` | nothing fixed (several properties fail; which one TLC meets first varies) | fails | 4,309 | 04s |
| `AsWrittenCoverage` | nothing fixed, only types and termination checked, so the whole state space is visited | no error | 327,517 | 02min 06s |
| `MutantNaiveClaim` | wrong fix: set `_response_type` before the request | fails `DoneMeansAccepted` | 4 | 02s |
| `MutantNaiveClaimFollowUp` | same | fails `FollowUpAfterAccept` | 290 | 02s |
| `MutantTrustEvery40060` | wrong fix: every 40060 is success | fails `SuccessIsReal` | 13,445 | 03s |
| `MutantWrongType` | mistake: record the late caller's type | fails `RecordedTypeIsRight` | 13,597 | 03s |
| `MutantLeakLock` | mistake: a cancelled call keeps the lock | fails `EveryCallReturns` | 18,437 | 05s |
| `MutantLeakLockEnd` | same | fails `CommandEnds` | 34,302 | 05s |

## Running it

```
python run_all.py <path to tlc.py>                        # every config, compared with the expected result
python <path to tlc.py> -config MissingLostAck.cfg InteractionResponse.tla      # one config
python <path to tlc.py> -coverage 1 -config InteractionResponse.cfg InteractionResponse.tla
../../.venv/Scripts/python repro/repro.py                 # the reproductions
```

`tlc.py` only wraps `java -cp tla2tools.jar tlc2.TLC`.

## Is the model big enough?

`-coverage 1` shows that every action is taken in `InteractionResponse` or in `AsWrittenCoverage`. Three are taken in only
one of them, as they should be. Waiting for the adapter's lock (`AdapterLock`) happens only without the proposed lock.
Reading the message back (`Fetch`) and waiting for the proposed lock (`GetLock`) happen only with the fixes.

Each named property fails in some config above, except two. `RightException` has no config of its own: it is violated in
the counterexample of `MissingLostAckLiveness` and by `repro.py`. `DeleteEnds` was never seen to fail; it depends only
on the fairness assumption.

The normal bounds are 2 tasks, 2 faults, 2 attempts per request, 2 calls in the command and 1 in the helper task. Each
bug needs at most 2 tasks and 2 faults. Larger bounds, with every bug fixed, also give no error:

| Raised to | Distinct states |
| --- | ---: |
| 3 faults | 640,900 |
| 3 faults and 3 attempts, 1 call in the command | 255,201 |
| 2 calls in the helper task | 470,264 |
| 3 calls in the command | 260,351 |

These four ran before the deletion steps were split into separately named actions. The split changed no behavior: the
main config has 224,804 states before and after it. More than two tasks were not tried. The adapter sends one request at a
time per interaction, so a third task can only wait like the second.

## Looked like bugs, but aren't

- **The `delete_after` task has no reference in the library.** Python may collect such a task. Here the event loop holds
  the timer or the socket it waits for, so it survives. `repro.py` checks this with forced collections.
- **`delete_after` longer than 15 minutes never deletes.** The token has expired by then. The documentation says failed
  deletions are ignored.
- **`Context.send` fails with "Unknown interaction" after 3 seconds without an answer.** That is Discord's limit, and
  the caller is told. The documented fallback to a channel message starts at 15 minutes.
- **`original_response()` returns an old copy after an edit.** The documentation says it is cached.
- **`Context.defer` raises when the interaction was already answered.** Documented; `typing()` is the forgiving one.
- **A follow-up may appear twice** if its reply is lost and the adapter retries. Every POST in the library has this
  trade-off.

## Known limits of the proposed design

- After a timeout or a dropped connection, `is_done()` can be false although Discord accepted the response. Nobody has
  told the library yet. The next answer finds out. `Context.send` then switches to a follow-up by itself. Code that calls
  `interaction.response` directly must catch `InteractionResponded`.
- If two calls are both left without a known outcome, the library cannot tell which one Discord accepted. `type` is then
  a guess, and `Context.send` may show its message twice rather than lose it.

## Assumptions TLC does not check

- Discord answers 40060 whenever a response was accepted earlier, also when 3 seconds have passed.
- Only this process answers the interaction, and only through `InteractionResponse`.
- Taking a free `asyncio.Lock` does not suspend, and a cancelled waiter does not keep the lock.
- Error handlers answer with `Context.send`, or by the pattern "follow up if `is_done()`, else respond, and follow up on
  `InteractionResponded`".

## Left out

- The adapter's lock bookkeeping and rate limits, and the view store. They have their own models.
- Follow-up retries, message contents, attachments, and the `defer` types for components.
- Group, cog and binding error handlers. They run in a row with the command's own handler and behave the same.
- Autocomplete errors: `_call` logs and drops them on purpose.

One more finding outside the model: when a **context menu** command fails, `Interaction.command_failed` stays `False`,
although its documentation covers it. `_call_context_menu` (`tree.py:1240`) never sets it; `_call` does. `repro.py`
confirms it.
