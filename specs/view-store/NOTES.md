# Notes: view-store model, paused

Temporary file. README.md replaces it.

## Done

- `ViewStore.tla`: messages, clicks, sends, edits, updates, persistent views, dynamic items. A view's end is one step.
- `ViewLife.tla`: how one view times out, is stopped, and is waited for.
- `ModalStore.tla`: modals with the same custom_id.
- `gen.py` writes all `.cfg` files. `run.sh NAME...` runs them in parallel through `tlc.py` (its path is absolute).
- `repro/fake.py`: a real `discord.Client` with only the two HTTP functions faked.
- `repro/bugs.py`: 27 tests of the right behavior. `repro/not_bugs.py`: 8 tests of things that look like bugs, or known gaps.

## Confirmed by a run

`bugs.py`: 27 of 27 fail on the current code. `not_bugs.py`: 8 of 8 pass.

| Bug | Where | In short |
|---|---|---|
| EndTakesOthers | view.py `remove_view`, `add_view` | A view that ends removes the buttons, tracking or modal of a newer view with the same custom_id. |
| OneMessageRemembered | view.py `_cache_key`, `_get_snapshot_diff` | A view on several messages is only removed from the last one. |
| SharedDynamic | view.py `remove_view`, `add_view` | One view's end or edit unregisters a DynamicItem class for everyone, even after `add_dynamic_items`. |
| DynamicOnlyNeverEnds | view.py `remove_view` | A view with only dynamic items leaves its class registered after `stop()`. |
| FailedEditUntracks | message.py, interactions.py `prevent_view_updates_for` | After a failed edit, the live view no longer follows message updates. |
| UnguardedEdit | interactions.py `edit_original_response`, webhook/async_.py `edit_message` | An older update overwrites the view during an edit. |
| CommandReplyUntracked | state.py `parse_message_update` | Views in replies to commands never follow message updates. |
| CancelledWait | view.py `wait` | Cancelling one `wait()` kills the view: no clicks, no timeout, other waiters are cancelled. |
| MadeOutsideLoop | view.py `__stopped is None` | A view made without a running loop drops clicks, never times out, and forgets `stop()`. |
| TimeoutChange | view.py `timeout` setter | A new timeout on a listening view takes effect late or never. |
| LinkOnlyNeverEnds | `is_dispatchable()` checks before `store_view` | `wait()` on a sent view with only links never returns. |
| ModalCrossUser | view.py `_modals` | Two users with the same form open: one modal gets both submissions or loses one. |

TLC, every bug fixed, no error (generated / distinct states, time):

| Config | States | Time |
|---|---|---|
| ViewStore | 434062 / 136098 | 19 s |
| TwoMessages | 151118 / 55410 | 17 s |
| Wide | 2741756 / 728542 | 34 s |
| OldMessages | 372780 / 101034 | 12 s |
| Deep | 3040548 / 760684 | 22 s |
| MoreViews (4 steps) | 10628752 / 2709728 | 157 s |
| ViewLife | 103020 / 19761 | 8 s |
| ModalStore | 257942 / 59588 | 30 s |

TLC, failed as intended:

| Config | Property |
|---|---|
| AsWritten | DynamicClickAnswered |
| ViewLifeAsWritten | OverMeansGone |
| ModalStoreAsWritten | SubmissionReachesModal |
| EndTakesOthers | ClickReachesView |
| EndTakesOthersUpdates | ViewFollowsMessage |
| EndTakesOthersPersistent | PersistentViewKept |
| EndTakesOthersModalLost | SubmissionHandled |
| OneMessageRemembered | NothingLeft |
| SharedDynamic | DynamicClickAnswered |
| DynamicOnlyNeverEnds | NothingLeft |
| FailedEditUntracks | ViewFollowsMessage |
| UnguardedEdit | EditNotUndone |
| CommandReplyUntracked | LookSettles |
| LinkOnlyNeverEnds | TimesOut |
| ModalCrossUser | OnlyOwnUser |

Coverage: every action was taken in ViewLife, and in Wide with slightly larger bounds than now.

A throwaway prototype of all the fixes passes `bugs.py` and `not_bugs.py` (35 of 35). It is not library code and was
not reviewed. Patch: `<scratchpad>/view-store-prototype.patch`. Existing tests in the partial copy: 398 pass, 18 fail.
On a rerun of the three files concerned, 16 failed both with the prototype and on an unmodified copy: `test_files.py`,
because `.gitignore` is missing there. The other two passed on the rerun in both copies:
`test_free_threaded_import_warning[disabled]` and `test_reconnecting_goes_on_until_it_works[failures3]`. Why they failed
once is not known; the machine was loaded.

## Not confirmed

- These configs never ran; they timed out waiting for a TLC slot: CancelledWait, CancelledWaitOthers,
  CancelledWaitTimeout, MadeOutsideLoop, MadeOutsideLoopWait, MadeOutsideLoopStop, TimeoutChange, TimeoutChangeNever,
  EndTakesOthersModal.
- Coverage of ModalStore since its `Send` guard changed, and of the final ViewStore bounds.
- That NotEarly can fail. No config shows it; it needs a deliberately broken model.
- That leaving LinkOnlyNeverEnds out of `Fixed` doesn't break ViewStore.
- The full existing suite against the prototype in a complete checkout.

## Assumptions to put in the README

- Edits of one message take turns. Two at once, answered in reverse order, give clicks to the wrong view
  (`not_bugs.py` shows it). Is that worth a fix? Undecided.
- Users don't click before the answer to the send or edit arrives. Such a click is lost (`not_bugs.py` shows it).
- A view's buttons don't change while a request with it is in flight.
- An update that arrives during an edit is skipped, so it's lost if that edit then fails.
- A view on several messages has one set of buttons; updates of any of them write to it.
- A user can't act elsewhere while a form is on screen, and the gateway delivers in order.
- Updates for replies to commands carry the deprecated `interaction` field. This is from the code and Discord's
  documentation as remembered, not from real traffic.

## Notes on the fixes

- The owner check can't be `item.view is view` alone: `remove_item` and `clear_items` set `item.view` to None, so
  those buttons would stay in the store. Compare the stored item object, and allow None.
- Count the views per dynamic class; don't hold the views. Views from `from_message` never end and would pile up.
- DynamicOnlyNeverEnds changes behavior: an unregistered class stops answering when its last view ends. Today it goes
  on until a restart. This needs a decision.
- UnguardedEdit in `edit_original_response` needs the message id, which the interaction has to remember.

## Next steps

1. `bash run.sh` with the nine configs that never ran, a few at a time.
2. Rerun with `EXTRA='-coverage 1'` for ViewStore, OldMessages and ModalStore.
3. Break ViewLife on purpose to see NotEarly fail; run ViewStore without LinkOnlyNeverEnds.
4. Write README.md, delete NOTES.md, `gen.py` and `run.sh`, commit, final reply.
