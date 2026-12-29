# Buttons, menus and modals: who answers a click

A *view* is a Python object with buttons and menus. The bot sends it with a message. When a user clicks, Discord sends
the bot an event with the message's id and the button's `custom_id`. The library looks up which view answers.
A *modal* is a form that opens on one user's screen. A *dynamic item* is a class that answers every button whose
`custom_id` matches a pattern.

A view *ends* when the app calls `stop()` or its timeout runs out. `await view.wait()` waits for that.

`discord/ui/view.py` keeps this in one object, `ViewStore`. A view enters it after a message was sent or edited, and
leaves when it ends. Most of what goes wrong here is one view's end or edit touching what belongs to another view.

Three models in TLA+ describe this. TLC, their checker, tries every possible order of events.

## What is modeled

| Model | What it covers | Code |
| --- | --- | --- |
| `ViewStore.tla` | Which view answers a click on which message. Sends, edits by all routes, failed requests, updates from Discord, persistent views, dynamic items. | `ViewStore` and `_ViewCacheSnapshot` in `ui/view.py`; the callers in `abc.py`, `channel.py`, `client.py`, `message.py`, `interactions.py`, `webhook/async_.py`; `parse_message_update` in `state.py` |
| `ViewLife.tla` | How one view starts, times out, is stopped and is waited for. | `BaseView` in `ui/view.py` |
| `ModalStore.tla` | Which modal gets a submission, if several have the same `custom_id`. | `ViewStore._modals`, `ui/modal.py`, `send_modal` in `interactions.py` |

In `ViewStore.tla` and `ModalStore.tla` a view may end at any moment. `ViewLife.tla` shows how that happens. In the code
an end is one step without an `await`, so it can be split like this.

The constant `Fixed` lists the bugs treated as fixed. Empty means the code as written.

## Bugs

All are reproduced against the real library by `repro/bugs.py`. Only the network is fake. Line numbers without a file
are in `discord/ui/view.py`.

| Name | What happens | Where | Trigger | Property violated | Config |
| --- | --- | --- | --- | --- | --- |
| `CancelledWait` | Cancelling one `view.wait()` kills the view. Clicks are thrown away, the timeout never fires, `on_timeout` never runs, the view stays in the store, and all other waiting tasks are cancelled too. | `:703` awaits a shared future directly | `asyncio.wait_for(view.wait(), 60)` runs out | `ClickHandled`, `WaitTellsTruth`, `TimesOut` | `CancelledWait*` |
| `EndTakesOthers` | A view that ends removes the buttons of a newer view with the same `custom_id`. Clicks on the newer one fail. It also stops the newer view from following its message. The same happens to modals. | `:970`, `:977`, `:984`, `:957` | Replace a view by a new one of the same class with fixed `custom_id`s; the old one times out later | `ClickReachesView`, `ViewFollowsMessage`, `PersistentViewKept`, `SubmissionReachesModal`, `SubmissionHandled` | `EndTakesOthers*` |
| `SharedDynamic` | When one view with a dynamic item ends or drops the item, the class is unregistered for all views, even if the app registered it with `add_dynamic_items`. | `:979`, `:959` | Any view with a dynamic item and an ordinary button times out | `DynamicClickAnswered` | `SharedDynamic` |
| `ModalCrossUser` | Modals with the same `custom_id` share one entry. One user's text goes to the modal of another user. The second submission is lost. | `:941`, `:1085` | Two users have the same form open, and its `custom_id` is fixed | `OnlyOwnUser`, `OldFormReachesEveryone` | `ModalCrossUser*` |
| `MadeOutsideLoop` | A view made while no event loop runs drops all clicks and never times out. `stop()` is forgotten, so a later `wait()` never returns. | `:612`, `:623`, `:669` | Make a view at import time. Allowed since 2.7 | `ClickHandled`, `OverMeansGone`, `WaitReturns` | `MadeOutsideLoop*` |
| `UnguardedEdit` | An update from Discord that arrives during an edit is written to the wrong state. The view that is being replaced gets the labels of its replacement, for good. Or the view being sent gets its old labels back. | `interactions.py:603`, `webhook/async_.py:2126` | Flip between ready-made pages with `edit_original_response` or `followup.edit_message`; the event is faster than the reply | `UpdateHitsShownView`, `EditNotUndone` | `UnguardedEdit*` |
| `OneMessageRemembered` | A view on several messages is removed only from the last one when it ends. The rest stays in memory, and hides a persistent view with the same `custom_id`. | `:961`, `:352` | Send one view twice, then stop it | `NothingLeft` | `OneMessageRemembered` |
| `TimeoutChange` | A new `view.timeout` on a view that is listening takes effect too late, or never. | `:334` | Shorten the timeout, or set one after `None` | `OnTime`, `TimesOut` | `TimeoutChange*` |
| `CommandReplyUntracked` | A view in the reply to a command or click never follows updates of its message. | `state.py:737` searches for the interaction's id, but views are stored by message id | Every reply through `interaction.response` | `LookSettles` | `CommandReplyUntracked` |

`CommandReplyUntracked` hides `UnguardedEdit` in such replies. Fixing only the first would spread the second.

## Proposed fixes

`proposed/fixes.patch` applies to commit 6a4a72e4. It is not applied to the library here. With it, all of `bugs.py`
passes, all 416 existing tests pass, `ruff format --check` passes, and pyright 1.1.394 prints the same 19 warnings and
0 errors as before.

- `CancelledWait`: await `asyncio.shield(future)`.
- `MadeOutsideLoop`: remember the result in a field. Only `wait()` makes a future.
- `TimeoutChange`: setting `timeout` restarts the timer of a view that is listening.
- `EndTakesOthers`: store the owner next to each button, and remove only what the view owns. A check of `item.view` is
  not enough: `remove_item` and `clear_items` set it to `None`, and those buttons would stay forever.
- `OneMessageRemembered`: remember the stored buttons per message instead of for the last one.
- `SharedDynamic`: count how many messages of views use a class. Remove it when the count drops to zero, unless the app
  registered it. The count doesn't hold the views, so they can be freed.
- `UnguardedEdit`: call `prevent_view_updates_for` in the two routes that don't. `edit_original_response` doesn't know
  the message's id, so the interaction remembers it from Discord's replies.
- `CommandReplyUntracked`: look up the message's id.
- `ModalCrossUser`: store a modal under its `custom_id` and the user it was sent to. A modal added with
  `Client.add_view` is stored for anyone. It answers only users who have no modal of their own with that `custom_id`.

`repro/callbacks.py` runs user code at awkward moments: `stop`, `edit`, `send`, `add_item`, `remove_item`, `clear_items`
and a new `timeout`, each from the callback, `interaction_check`, `on_error` and `on_timeout`. It also checks that ended
views and modals can be garbage collected. It passes with and without the patch.

### What users of the library would notice

- After the end of one view, dynamic buttons of other views keep answering.
- `view.timeout = x` counts from the assignment. Setting it on a listening view needs a running event loop.
- Views in replies to commands and clicks follow their messages again. That was so before 2.7.1.
- After a failed `edit_original_response` or `followup.edit_message` with a view, the old view no longer follows updates.
  `Message.edit` already behaves like that.
- A form that a user closes without submitting stays in memory until it times out, per user and `custom_id`. Today a
  fixed `custom_id` keeps only the last one. A generated `custom_id`, the default, keeps every one, today and after.

### Where the dynamic item rule can stop a button that answers today

The rule removes a class only where today's code also means to: a view ends, and its message has ordinary buttons. But
`EndTakesOthers` sometimes prevents that by accident. Example: view A (`ok` and a dynamic button) is on a message. View B,
with its own `ok`, was on that message before. B stops and wrongly removes A's `ok`. Then A stops. Today A's message seems
to have no ordinary buttons, so the class stays, and the dynamic button of the stopped view A goes on answering. With the
patch it stops, as it does today without B. A comparison of 1500 random histories with and without the patch found one
such case, and no other button that stopped answering.

Never removing a class would avoid even this, with less code. But then the dynamic buttons of every stopped or timed out
view would go on answering, which contradicts the documentation of `stop()`.

### Overlap with `tla/interaction-response`

Both patches change `InteractionResponse.send_modal` (`interactions.py:1295-1310`). Git reports one conflict there: take
`_respond` from that patch and `store_modal(modal, self._parent.user.id)` from this one. All other parts merge cleanly,
also in `webhook/async_.py`. With both, the 416 existing tests and the tests in `repro/` pass. `edit_original_response`
reads `response.type`. If that patch leaves it `None` because the accepted response isn't known, and no reply named the
message, the edit is unguarded, as today.

## Properties

| Property | Meaning |
| --- | --- |
| `ClickReachesView` | A click on a button of a view that is still going reaches that view, unless the app has taken the button out. |
| `DynamicClickAnswered` | The same for a dynamic button. A class that the app registered always answers. |
| `PersistentViewKept` | A view added without a message keeps its buttons until it ends or another such view takes them. |
| `NothingLeft` | Nothing of a view or modal is in the store once it has ended. |
| `ClassGoesWithLastView` | A dynamic class stays only while something needs it. Exception: see the known limits. |
| `ViewFollowsMessage` | The view that a message shows is the one that follows its updates, unless the last request failed. |
| `EditNotUndone` | While a message is edited, its earlier updates don't undo what the app did to the view. |
| `UpdateHitsShownView` | An update of a message only changes the view that the message shows. |
| `LookSettles` (liveness) | In the end a view on one message looks like that message, unless its last request failed. |
| `ClickHandled` | A click on a view that isn't over is never thrown away. |
| `OverMeansGone` | A view that is over isn't in the store, and says that it's finished. |
| `WaitTellsTruth` | `wait()` returns how the view ended. It raises `CancelledError` only in a task that was cancelled. |
| `OnTime`, `NotEarly` | A view times out exactly when its timeout has run out since the last click. |
| `TimesOut` (liveness) | A view that was sent with buttons and has a timeout ends. |
| `WaitReturns` (liveness) | Nobody waits forever for a view that is over. |
| `SubmissionReachesModal` | A submitted form reaches its own modal, if that is still going. |
| `OldFormReachesEveryone` | A form from before a restart reaches the modal that was added for everyone. |
| `OnlyOwnUser` | A modal gets text only from users it was sent to, unless it was added for everyone. |
| `SubmissionHandled` (liveness) | A submission is handled in the end, unless its modal ended. |

Every property is violated in at least one config below.

Fairness: Discord answers requests or they fail, updates and submissions arrive, time passes, and the event loop runs
what is ready. Nothing assumes that a user clicks, submits or closes anything, or that the app calls `stop()`.

## Configs

Run all of them, one after another, from this folder:

```
python run_all.py <path to tlc.py>
```

One of them: `python <path to tlc.py> -config ViewStore.cfg ViewStore.tla`. The result says which property is violated.
State counts of failing configs vary between runs, because TLC stops at the first error.

| Config | Model | Expected and actual result | Distinct states | Time |
| --- | --- | --- | --- | --- |
| `ViewStore` | `ViewStore` | no error | 108,782 | 13 s |
| `TwoMessages` | `ViewStore` | no error | 60,680 | 10 s |
| `Wide` | `ViewStore` | no error | 775,898 | 1 min 0 s |
| `OldMessages` | `ViewStore` | no error | 79,788 | 6 s |
| `Deep` | `ViewStore` | no error | 603,216 | 36 s |
| `MoreViews` | `ViewStore` | no error | 2,027,778 | 2 min 15 s |
| `ViewLife` | `ViewLife` | no error | 19,494 | 5 s |
| `ModalStore` | `ModalStore` | no error | 707,298 | 3 min 36 s |
| `MoreModals` | `ModalStore` | no error | 167,600 | 32 s |
| `AsWritten` | `ViewStore` | `DynamicClickAnswered` violated | 923 | 2 s |
| `ViewLifeAsWritten` | `ViewLife` | `OverMeansGone` violated | 16 | 1 s |
| `ModalStoreAsWritten` | `ModalStore` | `OldFormReachesEveryone` violated | 291 | 1 s |
| `EndTakesOthers` | `ViewStore` | `ClickReachesView` violated | 75,277 | 4 s |
| `EndTakesOthersUpdates` | `ViewStore` | `ViewFollowsMessage` violated | 26,137 | 3 s |
| `EndTakesOthersPersistent` | `ViewStore` | `PersistentViewKept` violated | 1,547 | 2 s |
| `EndTakesOthersModal` | `ModalStore` | `SubmissionReachesModal` violated | 12,957 | 2 s |
| `EndTakesOthersModalLost` | `ModalStore` | `SubmissionHandled` violated | 464,210 | 1 min 8 s |
| `OneMessageRemembered` | `ViewStore` | `NothingLeft` violated | 70,799 | 4 s |
| `SharedDynamic` | `ViewStore` | `DynamicClickAnswered` violated | 895 | 1 s |
| `UnguardedEdit` | `ViewStore` | `EditNotUndone` violated | 14,548 | 3 s |
| `UnguardedEditOldView` | `ViewStore` | `UpdateHitsShownView` violated | 13,657 | 2 s |
| `CommandReplyUntracked` | `ViewStore` | `LookSettles` violated | 29,246 | 3 s |
| `CancelledWait` | `ViewLife` | `ClickHandled` violated | 1,159 | 1 s |
| `CancelledWaitOthers` | `ViewLife` | `WaitTellsTruth` violated | 650 | 1 s |
| `CancelledWaitTimeout` | `ViewLife` | `TimesOut` violated | 28,386 | 3 s |
| `MadeOutsideLoop` | `ViewLife` | `ClickHandled` violated | 344 | 1 s |
| `MadeOutsideLoopStop` | `ViewLife` | `OverMeansGone` violated | 16 | 1 s |
| `MadeOutsideLoopWait` | `ViewLife` | `WaitReturns` violated | 43,341 | 4 s |
| `TimeoutChange` | `ViewLife` | `OnTime` violated | 2,987 | 1 s |
| `TimeoutChangeNever` | `ViewLife` | `TimesOut` violated | 34,418 | 4 s |
| `ModalCrossUser` | `ModalStore` | `OnlyOwnUser` violated | 1,786 | 1 s |
| `ModalCrossUserEveryone` | `ModalStore` | `OldFormReachesEveryone` violated | 597 | 1 s |
| `LimitDynamicOnly` | `ViewStore` | `LimitDynamicEnds` violated | 319 | 2 s |
| `LimitFailedEdit` | `ViewStore` | `LimitFollowsAfterRefusal` violated | 11,118 | 2 s |
| `LimitLinkOnly` | `ViewLife` | `LimitLinksTimeOut` violated | 19,494 | 3 s |
| `MutantNoRecheck` | `ViewLife` | `NotEarly` violated | 3,780 | 1 s |
| `MutantKeepClass` | `ViewStore` | `ClassGoesWithLastView` violated | 383 | 1 s |
| `MutantOneEntry` | `ModalStore` | `NothingLeft` violated | 1,095 | 1 s |

`Limit*` shows a known limit in the fixed design. `Mutant*` is the fixed design with a mistake made on purpose, for
properties that no bug here violates. In the configs that pass, every action is taken, with one exception:
`OldMessages` never sends, because its only message exists from the start.

The bounds: every bug needs at most two views or modals, two messages, three requests and one failure. The configs `Deep`,
`MoreViews` and `MoreModals` go one step further and find nothing new.

Tests, from the repository root:

```
python -m pytest -q specs/view-store/repro/bugs.py        # 29 fail: the bugs
python -m pytest -q specs/view-store/repro/not_bugs.py    # 13 pass
python -m pytest -q specs/view-store/repro/callbacks.py   # 37 pass
```

To test the patch, apply it to a checkout and start the same commands inside that checkout.

## Known limits

These stay as they are. `repro/not_bugs.py` shows each one that has a test.

| Limit | Why no fix |
| --- | --- |
| Two edits of one message at once, answered in reverse order: clicks go to the view whose answer came last, not to the one that users see. | Edits of one message should take turns. |
| Dynamic buttons on a message without ordinary buttons go on answering after their view has ended. | Existing bots may rely on it. It costs one table entry per dynamic class, not per view or message. |
| After a failed edit, the old view no longer follows updates of its message. Clicks still work. | Only changes made by other programs are missed. Following the message again would be wrong if Discord had applied the edit. |
| A view with only links or text never times out, so `wait()` never returns. | The code leaves out such views on purpose. With a fix, `on_timeout` would start to run for every text-only layout. |
| `View(timeout=0)` never times out. | The code treats 0 like `None`. |
| A click before the reply to the send or edit has arrived is lost. | The message's id isn't known yet. The gap is one network round trip. |
| A view on several messages has one set of buttons. Updates of any of the messages write to it. | That is what sharing a view means. |
| An older update that arrives after the reply to an edit changes the view until the edit's own update arrives. | It corrects itself. |
| One modal object submitted by two users at once: both may see the text of the second. | A modal keeps the text on itself. It's made for one submission. |

## Looked like bugs, but aren't

- A view that was replaced by an edit, or whose message was deleted, goes on until it times out. It may be on other
  messages, and only the app knows.
- A form that the user closed is kept until it times out. Discord doesn't tell the bot.
- A view that ends while its message is being sent isn't stored. The code checks for that.
- `wait()` on a view that was never sent waits forever. The timeout starts with the first send.
- A click on a button that the app has just taken out of the view is thrown away, even if the message still shows it.

## Assumptions that TLC doesn't check

- Edits of one message take turns. A view's buttons don't change while a request with that view is under way.
- While a form is on a user's screen, that user doesn't click anything else. Discord delivers a user's events in order.
- Users are slower than the reply to the request that shows a button or form.
- Updates of replies to commands and clicks carry the deprecated field `interaction`. Discord's documentation says so;
  it wasn't checked with recorded traffic. If they don't, `CommandReplyUntracked` has no effect today, and its fix does no harm.
- Everything runs on one event-loop thread.

## Left out

- `Client.remove_dynamic_items`, classes that share a pattern, and custom `asyncio` task factories.
- What a button's callback does, and whether an interaction was answered. See `specs/interaction-response`.
- `Client.clear`, which makes a new store.
