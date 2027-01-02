# Buttons, menus and modals: who answers a click

A *view* is a Python object with buttons and menus. The bot sends it with a message. When a user clicks, Discord sends
the bot an event with the message's id and the button's `custom_id`. The library looks up which view answers.
A *modal* is a form that opens on one user's screen. A *dynamic item* is a class that answers every button whose
`custom_id` matches a pattern.

A view *ends* when the app calls `stop()` or its timeout runs out. `await view.wait()` waits for that.

`discord/ui/view.py` keeps this in one object, `ViewStore`. A view enters it after a message was sent or edited, and
leaves when it ends. Most of what goes wrong here is one view's end or edit touching what belongs to another view.

Three models in TLA+ describe this. TLC, their checker, tries every possible order of events. They found ten bugs in
commit `6a4a72e4`. The library here has the fixes. "Today" and "as written", in this folder, mean that commit.

The models take some things for granted about the rest of the library. A comparison of these with the code found more
bugs, in commit `42bdac57`. They are in a [table of their own](#bugs-in-what-the-models-took-for-granted).

## What is modeled

| Model | What it covers | Code |
| --- | --- | --- |
| `ViewStore.tla` | Which view answers a click on which message. Sends, edits by all routes, failed requests, updates from Discord, persistent views, dynamic items. | `ViewStore` and `_ViewCacheSnapshot` in `ui/view.py`; the callers in `abc.py`, `channel.py`, `client.py`, `message.py`, `interactions.py`, `webhook/async_.py`; `parse_message_update` in `state.py` |
| `ViewLife.tla` | How one view starts, times out, is stopped and is waited for. | `BaseView` in `ui/view.py` |
| `ModalStore.tla` | Which modal gets a submission, if several have the same `custom_id`. Modals made at import time that are sent again and again, and `wait()` after each send. | `add_modal` and `dispatch_modal` of `ViewStore`, `ui/modal.py`, `send_modal` in `interactions.py` |

In `ViewStore.tla` and `ModalStore.tla` a view may end at any moment. `ViewLife.tla` shows how that happens. In the code
an end is one step without an `await`, so it can be split like this.

The constant `Fixed` lists the bugs treated as fixed. Empty means commit `6a4a72e4`. All names mean the library with all
fixes.

## Bugs

Commit `6a4a72e4` has these bugs, and line numbers are those of that commit. Those without a file are in
`discord/ui/view.py`. Each bug has a section with its name in `tests/test_view_store.py`, whose tests fail without its
fix.

| Name | What happens | Where | Trigger | Property violated | Config |
| --- | --- | --- | --- | --- | --- |
| `CancelledWait` | Cancelling one `view.wait()` kills the view. Clicks are thrown away, the timeout never fires, `on_timeout` never runs, the view stays in the store, and all other waiting tasks are cancelled too. | `:703` awaits a shared future directly | `asyncio.wait_for(view.wait(), 60)` runs out | `ClickHandled`, `WaitTellsTruth`, `TimesOut` | `CancelledWait*` |
| `MadeOutsideLoop` | A view made while no event loop runs drops all clicks and never times out. `stop()` is forgotten, so a later `wait()` never returns. A modal made like that works, until the app calls `wait()` once: after the next submission it is never stored again, and later `wait()` calls return at once. | `:612`, `:623`, `:669` | Make a view or modal at import time. Allowed since 2.7 | `ClickHandled`, `OverMeansGone`, `WaitReturns`, `WaitForThisSend` | `MadeOutsideLoop*` |
| `EndTakesOthers` | A view that ends removes the buttons of a newer view with the same `custom_id`. Clicks on the newer one fail. It also stops the newer view from following its message. The same happens to modals. | `:970`, `:977`, `:984`, `:957` | Replace a view by a new one of the same class with fixed `custom_id`s; the old one times out later | `ClickReachesView`, `ViewFollowsMessage`, `PersistentViewKept`, `SubmissionReachesModal`, `SubmissionHandled` | `EndTakesOthers*` |
| `ModalCrossUser` | Modals with the same `custom_id` share one entry. One user's text goes to the modal of another user. The second submission is lost. | `:941`, `:1085` | Two users have the same form open, and its `custom_id` is fixed | `OnlyOwnUser`, `OldFormReachesEveryone` | `ModalCrossUser*` |
| `OneMessageRemembered` | A view on several messages is removed only from the last one when it ends. The rest stays in memory, and hides a persistent view with the same `custom_id`. | `:961`, `:352` | Send one view twice, then stop it | `NothingLeft` | `OneMessageRemembered` |
| `SharedDynamic` | When one view with a dynamic item ends or drops the item, the class is unregistered for all views, even if the app registered it with `add_dynamic_items`. | `:979`, `:959` | Any view with a dynamic item and an ordinary button times out | `DynamicClickAnswered` | `SharedDynamic` |
| `TimeoutChange` | A new `view.timeout` on a view that is listening takes effect too late, or never. A new timeout of 0 doesn't switch off a running one. | `:334` | Shorten the timeout, or set one after `None` | `OnTime`, `TimesOut` | `TimeoutChange*` |
| `UnguardedEdit` | An update from Discord that arrives during an edit is written to the wrong state. The view that is being replaced gets the labels of its replacement, for good. Or the view being sent gets its old labels back. | `interactions.py:603`, `webhook/async_.py:2126` | Flip between ready-made pages with `edit_original_response` or `followup.edit_message`; the event is faster than the reply | `UpdateHitsShownView`, `EditNotUndone` | `UnguardedEdit*` |
| `OverlappingEdits` | While a second edit of a message is in flight, the update of the first one writes the old labels back into the view. | `:966`, reached from the answer to the first edit | Two users click at almost the same time, and both handlers edit the message | `EditNotUndone` | `OverlappingEdits` |
| `CommandReplyUntracked` | A view in the reply to a command never follows updates of its message. | `state.py:737` searches for the interaction's id, but views are stored by message id | Every reply to a command through `interaction.response` | `LookSettles` | `CommandReplyUntracked` |

`CommandReplyUntracked` hides `UnguardedEdit` and `OverlappingEdits` in such replies. Fixing only the first would spread
the other two.

### Bugs in what the models took for granted

Line numbers are those of commit `42bdac57`, which has the ten fixes above.

| Name | What happens | Where | Trigger | Property violated | Config |
| --- | --- | --- | --- | --- | --- |
| `NoMessageId` | A view that a webhook sends is stored without the ID of its message, like a persistent view. A newer view with the same `custom_id` takes its clicks. It also takes those of a persistent view, which gets none any more when the newer one has ended. | `webhook/async_.py:1975` | Send two views with the same fixed `custom_id` through a webhook of the bot, without `wait=True` | `ClickReachesView`, `ViewFollowsMessage`, `PersistentViewKept` | `NoMessageId*` |
| `LostFormReply` | A user closes a form and opens another one with the same `custom_id`. Discord opens it, but `send_modal` raises, because the answer got lost. The text of the new form goes to the old modal. | `interactions.py:1334` | A lost connection, a server error or a cancelled task at that moment | `LostFormReachesModal` | `LostFormReply` |
| `ClosedLoop` | A view or modal that is registered again in a new event loop can't be waited for or stopped. Both raise `RuntimeError`, and the view stays in the store. If it times out, `on_timeout` doesn't run. | `ui/view.py:637`, `:719` | The program calls `Client.run` a second time with the same view, and a task called its `wait()` the first time | `WaitTellsTruth`, `OverMeansGone` | `ClosedLoop*` |
| `FailedSubmit` | The bot answers a submitted form, and then its handler fails. Discord has closed the form, so no other submission can come. But the modal goes on, and `wait()` never returns. | `ui/modal.py:246` | `on_submit` raises after its answer, or the answer's reply gets lost, or `on_error` gives the answer, as in the examples | `AnsweredFormEnds` | `FailedSubmit` |

`NoMessageId` also happens if Discord's answer to a response has the message but not the field `response_message_id`. Discord
documents the field as optional and doesn't say when it is missing. Only a fake Discord has done that so far.

## Fixes

- `NoMessageId`: ask Discord to wait, and use the ID of the message in the answer, also in that of a response. The caller
  of `Webhook.send` still gets `None` without `wait=True`.
- `LostFormReply`: store the modal also if `send_modal` raises, unless Discord certainly refused it. If it didn't open
  either, that does no harm: the user did something else after the older form, so they can't have that open any more.
- `ClosedLoop`: forget a future whose event loop is closed. Nobody can wait for it any more. The same goes for the timer.
- `FailedSubmit`: when `on_submit` or `on_error` has failed, stop the modal if the interaction was answered or may have
  been. A deferral is an answer. If certainly nobody answered, the modal goes on, because Discord leaves the form open and
  says "Something went wrong. Try again.". `MutantEndUnanswered` ends it then too, and the second try is lost.
- `CancelledWait`: await `asyncio.shield(future)`.
- `MadeOutsideLoop`: remember the result in a field. Only `wait()` makes a future. A modal made while no event loop runs
  can be used again: `send_modal` and `Client.add_view` start it again, with a new future. It then also answers other
  users who still have it open. Views, and modals made inside a loop, end for good.
- `EndTakesOthers`: store the owner next to each button, and remove only what the view owns. A check of `item.view` is
  not enough: `remove_item` and `clear_items` set it to `None`, and those buttons would stay forever.
- `ModalCrossUser`: store a modal under its `custom_id` and the user it was sent to. A modal added with
  `Client.add_view` is stored for anyone. It answers only users who have no modal of their own with that `custom_id`.
  This table holds weak references, and the lookup skips modals that have finished. The library keeps a modal alive only
  while it is listening and still has an entry in the table. When the last entry goes to another modal, no submission can
  find it any more: the lookup knows only the table. `KeptWhileReachable` checks this. A timeout goes on, and keeps the
  modal alive until it runs out.
- `OneMessageRemembered`: remember the stored buttons per message instead of for the last one.
- `SharedDynamic`: count how many messages of views use a class. Remove it when the count drops to zero, unless the app
  registered it. The count doesn't hold the views, so they can be freed.
- `TimeoutChange`: setting `timeout` restarts the timer of a view that is listening. Only the thread of the event loop where
  the view listens can do that. In another thread, also in one that runs an event loop of its own, the new timeout counts
  when the old one runs out, as today. The view remembers its loop. If it was added before the client ran, it asks the
  client.
- `UnguardedEdit`: call `prevent_view_updates_for` in the two routes that don't. `edit_original_response` doesn't know
  the message's id, so the interaction remembers it from Discord's replies.
- `OverlappingEdits`: `prevent_view_updates_for` becomes a context manager around the request. It counts the edits in
  flight, and the message is followed again only after the last one.
- `CommandReplyUntracked`: look up the message's id.

### What users of the library notice

- After the end of one view, dynamic buttons of other views keep answering.
- `view.timeout = x` counts from the assignment. `view.timeout = 0` means no timeout, like `View(timeout=0)`. Today a timer
  that is already running still ends the view.
- A modal made at import time can still be sent and submitted any number of times. `is_finished()` returns `True` between a
  submission and the next send; today it returns `False` unless the app calls `wait()`.
- A modal made at import time with a `timeout` now times out. Then `on_timeout` runs, and submissions are dropped until the
  modal is sent again. Today it never times out. The default is no timeout.
- `Webhook.send` with buttons or menus returns when Discord has saved the message, and raises if it couldn't. Before, such
  a message got lost without an error, unless `wait=True` was given.
- After a `send_modal` that raised, the modal listens and its timeout runs, unless Discord certainly refused it.
- A modal ends after a failed submission that was answered. An app that sends the same modal object again after such a
  failure needs a new object, as after a submission that worked.
- Views in replies to commands and clicks follow their messages again. That was so before 2.7.1.
- After a failed `edit_original_response` or `followup.edit_message` with a view, the old view no longer follows updates.
  `Message.edit` already behaves like that. With overlapping edits, a failure of the last one to end has this effect too.
- A form that a user closes without submitting stays in memory until it times out or the same user gets another one with
  that `custom_id`. So a fixed `custom_id` keeps at most one form per user. Today it keeps one for all users. A generated
  `custom_id`, the default, keeps every form until it times out, as today.
- A modal made at import time costs one table entry per user who ever opened it, for as long as the modal exists. See below.

### What a modal made at import time costs

Such a modal is one object, but its table entries stay, also after a submission: a user may still have it open when it is
sent to somebody else. Measured with Python 3.14:

| Users who ever opened it | Memory | A full `gc.collect()` |
| --- | --- | --- |
| 10,000 | 2.1 MiB | 49 ms |
| 100,000 | 23 MiB | 70 ms |
| 1,000,000 | 219 MiB | 310 ms |

One entry per `custom_id` instead of one per user would be cheaper, but it brings `ModalCrossUser` back, because who has
which form open is known per user. `MutantOneEntry` shows it: with two such modals with one `custom_id`, for example a form
in two languages, one user's text goes to the form of the other. It also happens with one such modal, if a user submits a
form of their own whose modal has ended: the text goes to the shared one. Removing the entry after a submission isn't
right either. The same user may have got the modal again while `on_submit` was running.

### Where the dynamic item rule can stop a button that answers today

The rule removes a class only where the code of today also means to: a view ends, and its message has ordinary buttons. But
`EndTakesOthers` sometimes prevents that by accident. Example: view A (`ok` and a dynamic button) is on a message. View B,
with its own `ok`, was on that message before. B stops and wrongly removes A's `ok`. Then A stops. Today A's message seems
to have no ordinary buttons, so the class stays, and the dynamic button of the stopped view A goes on answering. With the
fix it stops, as it does today without B. It takes a rare order of events.

A comparison of 1000 random histories with and without the fixes, with modals of both kinds, overlapping edits and held
answers, found no click or submission that reached the right view or modal today and misses it with the fixes. Not counted:
clicks after answers in another order (see the known limits), and forms whose modal is over because, unlike today, it got
its own earlier submission.

Never removing a class would avoid even this, with less code. But then the dynamic buttons of every stopped or timed out
view would go on answering, which contradicts the documentation of `stop()`.

## Properties

| Property | Meaning |
| --- | --- |
| `ClickReachesView` | A click on a button of a view that is still going reaches that view, unless the app has taken the button out. |
| `DynamicClickAnswered` | The same for a dynamic button. A class that the app registered always answers. |
| `PersistentViewKept` | A view added without a message keeps its buttons until it ends or another such view takes them. |
| `NothingLeft` | Nothing of a view is in the store once it has ended. No submission reaches a modal that has ended. |
| `ClassGoesWithLastView` | A dynamic class stays only while something needs it. Exception: see the known limits. |
| `ViewFollowsMessage` | The view that a message shows is the one that follows its updates, unless the last request failed. |
| `EditNotUndone` | While a message is edited, its earlier updates don't undo what the app did to the view. |
| `UpdateHitsShownView` | An update of a message only changes the view that the message shows. |
| `LookSettles` (liveness) | In the end a view on one message looks like that message, unless its last request failed or overlapping edits changed places. |
| `ClickHandled` | A click on a view that isn't over is never thrown away. |
| `OverMeansGone` | A view that is over isn't in the store, and says that it's finished. |
| `WaitTellsTruth` | `wait()` returns how the view ended. It raises `CancelledError` only in a task that was cancelled. |
| `OnTime`, `NotEarly` | A view times out exactly when its timeout has run out since the last click. 0 never runs out. A timeout set in another thread, with or without an event loop, may count late. |
| `TimesOut` (liveness) | A view that was sent with buttons and has a timeout ends. Exception: it had none, and another thread set it. |
| `WaitReturns` (liveness) | Nobody waits forever for a view that is over. |
| `SubmissionReachesModal` | A submitted form reaches its own modal, if that is still going. A modal made at import time is going again once it was sent again. |
| `KeptWhileReachable` | The library keeps a modal alive exactly as long as it is going and a submission can find it. |
| `WaitForThisSend` | `wait()` after a `send_modal` returns only if the modal ended after that send. |
| `LostFormReachesModal` | The same after a `send_modal` that raised, if the form may have opened all the same. |
| `OldFormReachesEveryone` | A form from before a restart reaches the modal that was added for everyone. |
| `OnlyOwnUser` | A modal gets text only from users it was sent to, unless it was added for everyone. |
| `AnsweredFormEnds` | A modal has ended once a submission of it passed the check and was answered. |
| `UnansweredChangesNothing` | A submission that fails without an answer changes nothing, also for other submissions of the modal. |
| `SubmissionHandled` (liveness) | A submission is handled in the end, unless its modal ended. |

Every property is violated in at least one config below.

Fairness: Discord answers requests or they fail, updates and submissions arrive, time passes, and the event loop runs
what is ready. Nothing assumes that a user clicks, submits or closes anything, or that the app calls `stop()`.

## Configs

From this folder, with Java and `tla2tools.jar`:

```
java -cp tla2tools.jar tlc2.TLC -config ViewStore.cfg ViewStore.tla   # one config
python run_all.py "java -cp tla2tools.jar tlc2.TLC -workers 4"        # all, compared with the expected results
```

`run_all.py` runs them one after another, which took about 3 hours on a busy computer. With names of configs at
the end, it runs only those. The times below are with 4 workers. State counts of failing configs vary between runs,
because TLC stops at the first error.

| Config | Model | Expected and actual result | Distinct states | Time |
| --- | --- | --- | --- | --- |
| `ViewStore` | `ViewStore` | no error | 239,230 | 24 s |
| `TwoMessages` | `ViewStore` | no error | 60,840 | 9 s |
| `Wide` | `ViewStore` | no error | 942,918 | 53 s |
| `OldMessages` | `ViewStore` | no error | 636,792 | 51 s |
| `Deep` | `ViewStore` | no error | 4,484,716 | 3 min 21 s |
| `MoreViews` | `ViewStore` | no error | 5,365,178 | 6 min 13 s |
| `ViewLife` | `ViewLife` | no error | 53,466 | 23 s |
| `NewEventLoop` | `ViewLife` | no error | 43,586 | 44 s |
| `ModalStore` | `ModalStore` | no error | 2,690,096 | 52 min 49 s |
| `MoreModals` | `ModalStore` | no error | 3,111,232 | 2 min 11 s |
| `ImportedModal` | `ModalStore` | no error | 3,220,904 | 35 min 19 s |
| `ImportedModalWaits` | `ModalStore` | no error | 540,407 | 3 min 35 s |
| `ImportedAndOwn` | `ModalStore` | no error | 9,144,619 | 22 min 8 s |
| `FailedForms` | `ModalStore` | no error | 462,204 | 3 min 39 s |
| `FailedFormsOfOneUser` | `ModalStore` | no error | 868,784 | 6 min 2 s |
| `AsWritten` | `ViewStore` | `DynamicClickAnswered` violated | 1,164 | 2 s |
| `ViewLifeAsWritten` | `ViewLife` | `OverMeansGone` violated | 24 | 2 s |
| `ModalStoreAsWritten` | `ModalStore` | `OldFormReachesEveryone` violated | 339 | 7 s |
| `EndTakesOthers` | `ViewStore` | `ClickReachesView` violated | 68,719 | 5 s |
| `EndTakesOthersUpdates` | `ViewStore` | `ViewFollowsMessage` violated | 22,863 | 4 s |
| `EndTakesOthersPersistent` | `ViewStore` | `PersistentViewKept` violated | 5,683 | 2 s |
| `EndTakesOthersModal` | `ModalStore` | `SubmissionReachesModal` violated | 5,645 | 4 s |
| `EndTakesOthersModalLost` | `ModalStore` | `SubmissionHandled` violated | 261,680 | 1 min 17 s |
| `OneMessageRemembered` | `ViewStore` | `NothingLeft` violated | 44,919 | 7 s |
| `SharedDynamic` | `ViewStore` | `DynamicClickAnswered` violated | 1,455 | 2 s |
| `UnguardedEdit` | `ViewStore` | `EditNotUndone` violated | 12,165 | 3 s |
| `UnguardedEditOldView` | `ViewStore` | `UpdateHitsShownView` violated | 15,706 | 3 s |
| `OverlappingEdits` | `ViewStore` | `EditNotUndone` violated | 47,288 | 5 s |
| `CommandReplyUntracked` | `ViewStore` | `LookSettles` violated | 40,384 | 5 s |
| `NoMessageId` | `ViewStore` | `ClickReachesView` violated | 15,701 | 31 s |
| `NoMessageIdUpdates` | `ViewStore` | `ViewFollowsMessage` violated | 462 | 4 s |
| `NoMessageIdPersistent` | `ViewStore` | `PersistentViewKept` violated | 2,203 | 15 s |
| `LostFormReply` | `ModalStore` | `LostFormReachesModal` violated | 186 | 3 s |
| `ClosedLoop` | `ViewLife` | `WaitTellsTruth` violated | 223 | 5 s |
| `ClosedLoopStop` | `ViewLife` | `OverMeansGone` violated | 1,787 | 4 s |
| `FailedSubmit` | `ModalStore` | `AnsweredFormEnds` violated | 167 | 5 s |
| `CancelledWait` | `ViewLife` | `ClickHandled` violated | 2,252 | 2 s |
| `CancelledWaitOthers` | `ViewLife` | `WaitTellsTruth` violated | 1,125 | 2 s |
| `CancelledWaitTimeout` | `ViewLife` | `TimesOut` violated | 66,208 | 5 s |
| `MadeOutsideLoop` | `ViewLife` | `ClickHandled` violated | 553 | 2 s |
| `MadeOutsideLoopStop` | `ViewLife` | `OverMeansGone` violated | 24 | 1 s |
| `MadeOutsideLoopWait` | `ViewLife` | `WaitReturns` violated | 54,534 | 5 s |
| `MadeOutsideLoopModal` | `ModalStore` | `WaitForThisSend` violated | 7,209 | 5 s |
| `MadeOutsideLoopModalWait` | `ModalStore` | `WaitReturns` violated | 624 | 4 s |
| `TimeoutChange` | `ViewLife` | `OnTime` violated | 6,667 | 2 s |
| `TimeoutChangeNever` | `ViewLife` | `TimesOut` violated | 71,063 | 5 s |
| `ModalCrossUser` | `ModalStore` | `OnlyOwnUser` violated | 1,290 | 4 s |
| `ModalCrossUserEveryone` | `ModalStore` | `OldFormReachesEveryone` violated | 550 | 9 s |
| `LimitDynamicOnly` | `ViewStore` | `LimitDynamicEnds` violated | 382 | 2 s |
| `LimitFailedEdit` | `ViewStore` | `LimitFollowsAfterRefusal` violated | 7,720 | 3 s |
| `LimitReverseAnswers` | `ViewStore` | `LimitAnyOrder` violated | 86,250 | 6 s |
| `LimitTwoForms` | `ModalStore` | `SubmissionReachesModal` violated | 1,352 | 11 s |
| `LimitLinkOnly` | `ViewLife` | `LimitLinksTimeOut` violated | 53,466 | 5 s |
| `MutantNoRecheck` | `ViewLife` | `NotEarly` violated | 4,883 | 2 s |
| `MutantKeepClass` | `ViewStore` | `ClassGoesWithLastView` violated | 542 | 2 s |
| `MutantThreadCancels` | `ViewLife` | `TimesOut` violated | 39,654 | 5 s |
| `MutantNoReuse` | `ModalStore` | `SubmissionReachesModal` violated | 304 | 6 s |
| `MutantForgetUsers` | `ModalStore` | `SubmissionReachesModal` violated | 1,826 | 7 s |
| `MutantNoFinishedCheck` | `ModalStore` | `NothingLeft` violated | 65 | 4 s |
| `MutantDropTooEarly` | `ModalStore` | `SubmissionReachesModal` violated | 2,001 | 9 s |
| `MutantKeepReplaced` | `ModalStore` | `KeptWhileReachable` violated | 91 | 4 s |
| `MutantOneEntry` | `ModalStore` | `SubmissionReachesModal` violated | 2,840 | 5 s |
| `MutantEndUnanswered` | `ModalStore` | `UnansweredChangesNothing` violated | 160 | 3 s |

`Limit*` shows a known limit in the fixed design. `Mutant*` is the fixed design with a mistake made on purpose, for
properties that no bug here violates. In the configs that pass, every action is taken, with these exceptions:
`OldMessages` never sends, because its only message exists from the start. `ModalStore` has no `wait()`; the other modal
configs do. `ViewLife` has one event loop, and `NewEventLoop` has two. Submissions fail only in the
two `FailedForms*` configs.

`MoreModals` checks safety with one user and three ordinary modals. Any permutation of the three names preserves
the initial states, the steps and the invariants. For example, renaming a modal in a pending request also renames
it in the table, on the screen and in the waiter and handler records. TLC explores one representative per set of
renamings. Users, imported modals and the special values keep their identities. The liveness runs use no symmetry.

The bounds: every bug needs at most two views or modals, two messages, three requests and one failure. The configs `Deep`,
`MoreViews`, `MoreModals` and `ImportedModal` go one step further and find nothing new.

## Tests

From the repository root:

```
python -m pytest tests/test_view_store.py tests/test_view_callbacks.py tests/test_view_end_to_end.py
python specs/view-store/mutations.py
```

- `tests/test_view_store.py` has a section for each bug, for two mistakes that a fix could make, and for the known limits.
  The network and the clock are fake (`tests/fake_views.py`), so a test decides in which order things happen. One test
  runs two submissions of a form through every order and every pair of ends that `ModalStore.tla` has.
- `tests/test_view_callbacks.py` runs user code at awkward moments: `stop`, `edit`, `send`, `add_item`, `remove_item`,
  `clear_items` and a new `timeout`, each from the callback, `interaction_check`, `on_error` and `on_timeout`. It also
  checks that ended views and modals can be garbage collected.
- `tests/test_view_end_to_end.py` logs a `Bot` in to a fake Discord on 127.0.0.1. Buttons are clicked while an edit is on
  its way, a menu is replaced and times out, and a form is opened again and again.
- `mutations.py` first runs these tests on an unchanged copy of the library. Then it takes one part of the fixes out at a
  time, and a test notices each.

## Known limits

These stay as they are. The last section of `tests/test_view_store.py` shows most of them.

| Limit | Why no fix |
| --- | --- |
| Two edits of one message at once, answered in reverse order: clicks go to the view whose answer came last, not to the one that users see. | Edits with different views should take turns. |
| One user runs two commands at once, and both answer with a form with the same `custom_id`. If Discord's answers change places, or one gets lost, the text can go to the form that isn't on the screen. | Discord wants a form within 3 seconds of the command, so the user has to run both within that time. A submission doesn't say which form it is of. Forms with a generated `custom_id`, the default, can't be mixed up. |
| `wait()` goes on if a submission failed, nobody answered, and the user gives up. | Discord doesn't tell the bot that the user closed the form. The same happens if they close it without submitting. A `timeout` helps. |
| `wait()` goes on if `interaction_check` refused the submission, also if the user got an answer, which closes the form. | Otherwise `wait()` would return as if the refused text was fine, and a user who may not use a form could end it for others who have the same modal open. A `timeout` helps. |
| A modal made at import time that several users have open ends with the first submission that succeeds, or that fails and is answered. The others are answered again only after the next send. | As today. A modal is one form with one result, and `wait()` can't tell whose submission it was. |
| A new timeout for a view that has none, set in another thread, never starts. | As today. Only the thread of the view's event loop can start a timer. |
| Dynamic buttons on a message without ordinary buttons go on answering after their view has ended. | Existing bots may rely on it. It costs one table entry per dynamic class, not per view or message. |
| After a failed edit, the old view no longer follows updates of its message. Clicks still work. | Only changes made by other programs are missed. Following the message again would be wrong if Discord had applied the edit. |
| A view with only links or text never times out, so `wait()` never returns. Only `interaction.response.send_message` starts its timeout. | The other routes leave out such views on purpose. With a fix, `on_timeout` would start to run for every text-only layout. |
| `edit_original_response` is unguarded if no reply named the message and the library doesn't know that a deferred edit was accepted, for example after a lost connection. | As today. Nothing says which message it edits. |
| A timeout of 0 never runs out. | The code treats 0 like `None`. |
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

- A view's buttons aren't added or removed while a request with that view is under way. Their labels may change.
- Another program doesn't edit a message while the bot is editing it. The update would be missed.
- While a form is on a user's screen, that user doesn't click anything else. Discord delivers a user's events in order.
- Users are slower than the reply to the request that shows a button or form. After a server error that takes longer: the
  library tries again after a second, and up to four more times.
- Updates of replies to commands carry the deprecated field `interaction`. The real Discord did that in the check for
  `CommandReplyUntracked`. Replies to clicks didn't carry it, so their views were always found.
- Discord shows a form again if nobody answered its submission within 3 seconds. That is how
  [an issue](https://github.com/discord/discord-api-docs/issues/5510) describes it. It wasn't tried with the real Discord,
  because a bot can't submit a form.
- At most two submissions of one form by one user are handled at once. Each try takes more than 3 seconds.
- An event loop ends before the next one starts, and it is closed then, as `asyncio.run` does.
- Everything runs on one event-loop thread, except that another thread may set `timeout`, with or without a loop of its own.

## Left out

- `Client.remove_dynamic_items`, classes that share a pattern, and custom `asyncio` task factories. A test in
  `tests/test_view_callbacks.py` adds and removes classes from a callback, with and without `asyncio.eager_task_factory`.
- What a button's callback does, and whether an interaction was answered. See `specs/interaction-response`.
- `Client.clear` in `ViewStore.tla` and `ModalStore.tla`. It makes a new store. Tests use a modal and a view again after
  it. After it, a view of the old store gets no clicks until it is added again, and `wait()` goes on waiting.
