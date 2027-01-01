# What the library remembers about things that the bot edits

The library keeps copies of messages, threads and scheduled events. The bot edits the real ones at Discord over HTTP.
Discord answers each request with a *reply* on that connection, and tells every bot about each change with an *event* on
another one, the gateway. Nothing says which of the two comes first, and neither has a version number. The event came first in
117 of 120 measured edits, and the reply in the other 3. So both orders happen, and a reply that tells nothing new is the normal case.
Other people change the same things at the same time.

Two things can go wrong. A late reply can write an old value over a newer one. And an edit that is built from an old copy
can undo another edit at Discord.

## What the library can promise

| | Promise | Not promised |
| --- | --- | --- |
| One value with updates, like `Message.pinned` | When all replies and events have arrived, the cached value is right, unless two changes overlapped and their events changed places. After `await message.pin()` it shows the pin, if nobody else changes it and the events of earlier changes have arrived. | That the value never goes back for a moment. An old event can arrive after the reply, until the next one corrects it. |
| One value without updates, on a message that was fetched or sent | It shows what the last reply said. If the bot's calls don't overlap, that is its last call. | Changes by others. |
| A list that can only be replaced, like tags, files and the features of a server | `add`, `remove` and `Guild.edit` undo no earlier call of this bot, and nothing that others did before the call. | What others do between the library's read and its edit, usually a fraction of a second. Discord has no "replace only if unchanged". |
| The number of votes | The final result of a poll is exact and stays, in whatever order the events come. | Votes while the poll runs, and until its final result arrives, are approximate. |
| The number of interested users | It is exact for scheduled events that were created while the bot was connected. | For older ones it is 0, because no event has the number. Only a fetch tells it. |

## The models

| Model | What it covers | Code |
| --- | --- | --- |
| `OneValue.tla` | A yes/no value, and three kinds of calls: one sets it, one reads it, and one edits something else | `pin`, `unpin` and the `thread` of a fetched message in `message.py`; `parse_message_update` and `parse_thread_update` in `state.py` |
| `ListEdit.tla` | A list that is replaced as a whole. Five ways to get the rest of the list | `add_tags`, `remove_tags`, `create_tag`, `add_files`, `remove_attachments`; `edit` with tags; `Guild.edit` with `community`, `discoverable`, `invites_disabled` or `raid_alerts_disabled` |
| `PollCount.tla` | Votes, the end of a poll, and the two events with its result | `poll.py`, and the parsers in `state.py` |
| `Interested.tla` | The number of users who are interested in a scheduled event | `scheduled_event.py`, and the parsers in `state.py` |

The constant `Fixed` lists the bugs that are treated as fixed. The configs ending in `AsWritten` have none of the fixes.

## Bugs

"Before" is commit `426b4a3f`. The tests are in `tests/test_cached_edits.py` and `tests/test_attachment_edits.py`.

| Name | What happened before | Config |
| --- | --- | --- |
| `LatePinReply` | The bot pins a message and somebody unpins it. If the reply to the pin comes after both events, `message.pinned` is `True` for good. | `LatePinReply` |
| `ThreadRewound` | The bot fetches a message that started a thread, and the thread changes meanwhile. The state from before the change is written over the cached thread. | `ThreadRewound` |
| `StaleList` | `add_tags(a)` and then `add_tags(b)`: the second call doesn't know of `a` yet, and removes it. The same for `remove_tags`, `create_tag`, `add_files`, `remove_attachments`, and for the features of a server in `Guild.edit`. The objects that `create_thread()`, `send()` and `original_response()` return get no events at all, so there a second call always undid the first. | `StaleList`, `StaleListOthers` |
| `FinalIgnored` | The update of a message with the final result of its poll is ignored. | `FinalIgnored`, `FinalIgnoredForGood` |
| `LateEndReply` | The reply to `Poll.end()` comes after the final result, and puts the earlier count back. | `LateEndReply` |
| `UncachedVoter` | A vote of a user who isn't cached isn't counted. | `UncachedVoter` |
| `MissingIsZero` | An update of a scheduled event without the number of interested users sets it to 0. | `MissingIsZero` |
| `StepsIgnored` | Users who join or leave don't change the number. | `StepsIgnored` |

## Rules of the fixes, and why not simpler ones

| Rule | Simpler rule | What TLC finds with that |
| --- | --- | --- |
| The reply to a pin is ignored if an update has told the value since the call began. It is also ignored if the library knew the value before and any update came | Ignore the reply after any update | `CarelessAnyEventCounts`: an update from before the pin makes the message look unpinned |
| | Ignore the reply if an update has *changed* the value since | `CarelessChangesCount`: with two overlapping calls, the first reply undoes the second call |
| | Ignore the reply if the library knew the value before, also without any update | `CarelessKnownIsEnough`: on a message without updates, two overlapping calls leave the value of the older one, whatever order the replies come in |
| | Never write the value, and wait for the update | `CarelessNeverWrites`: not pinned after `await pin()`. `CarelessNeverWritesNoEvents`: for good, if the message gets no updates |
| `add` and `remove` read the list first, and calls for one list take turns | Take the list from the last reply | `CarelessAdoptInTurn`: an old event puts the old list back before the next call |
| | Read, but don't take turns | `CarelessNoTurns`: two calls read the same list |
| A poll that is final stays final | Take every update | `CarelessOldUpdateAfterTheEnd` |
| No votes count after the final result | Count every vote | `CarelessVotesAfterTheEnd` |
| An answer that the result doesn't list has no votes | Keep its count | `CarelessUnlistedKept` |
| The number of interested users changes only if it was told once | Count from 0 | `CarelessGuessUnknown` |

## If events change places

Discord can send the events of two requests that overlap in either order. Requests overlap if the second one starts before the first one
has its reply. They can come from the bot, or one of them from somebody else. These properties need no order at all:

| Config | What holds with events in any order |
| --- | --- |
| `ListEditAnyOrder`, `ListEditReplaceAnyOrder` | No edit of a list undoes what it doesn't mention. `add` and `remove` read the list from Discord, so events don't matter for them. |
| `PollCountAnyOrder` | The cached poll gets its exact final result, and keeps it. |
| `InterestedAnyOrder` | The number of interested users is right in the end. The events only say "one more" or "one less". |

The cached copy of a pin or a list does need it. If the newest event isn't the last one, an old value stays in the cache
(`LimitOverlappingCalls`, `LimitListAnyOrder`), until something about the message or thread changes again. Nothing in the events or
replies shows that they are in the wrong order. With `pin()` and `unpin()` at once, the last event was right in 22 of 24 tries, and so
was the last reply, but not in the same ones. So neither can correct the other: some orders come out right that a library which
believes the last reply gets wrong, and the other way round. In 3 of 16 tries with an unpin, an edit of the text and a pin at
once, the last event was an old one too. A bot that waits for each of its pins before the next one avoids it, as far as its own changes go.

## Known limits

| Config | What can still happen |
| --- | --- |
| `LimitOldEventShown` | An old event hides for a moment what a reply has told. |
| `LimitShownAfterTwoCalls` | `unpin()` and then `pin()` while an event from before both is late: `pinned` can be `False` after the second call, until its event arrives. The same events come if somebody else unpins it again, so the library can't tell. |
| `LimitShownAfterCall` | The same, if somebody else changes it. |
| `LimitNoEventsOverlap` | Two overlapping `pin()` and `unpin()` calls on a message without updates: the last reply wins, and it can be that of the older call. |
| `LimitOthersDuringCall` | What others change between the read and the edit of a list is undone. |
| `LimitOverlappingCalls` | `pin()` and `unpin()` of one message at once: their events can change places, and the cache keeps the older value. |
| `LimitOverlappingEdit` | The same with `pin()` and an edit of the text at once. The update of the edit has the whole message, so it can bring back the older value. |
| `LimitShownAnyOrder` | The same with somebody else's change: `pinned` can be wrong right after `pin()`. |
| `LimitListAnyOrder` | The same for the cached tags. The tags at Discord are right. |
| `LimitInterestedAnyOrder` | If Discord told the number in updates, it could be wrong after events that changed places. It doesn't. |
| `LimitAbandoned` | A call that is cancelled during its request gives up its turn, but Discord can still carry out the request later. |
| `LimitSetsDontWait` | A call that replaces the whole list takes turns with `add` and `remove` for tags. `Message.edit(attachments=...)` doesn't, so it can be undone by an `add_files` at the same moment. |
| `LimitCountAfterEnd` | A vote whose event comes after the reply to `Poll.end()` counts twice, because the reply has it already. The final result corrects it. |
| `LimitMayNotRead` | The bot may not read the message history, so it can't read the files of its own message before it adds one. It uses the list of the message object, as before the fix, and a second call on the same object undoes the first. |
| `LimitRunningCount` | Votes of a running poll are miscounted if votes and updates of the message change places. The final result corrects it. |

Calls on a `SyncWebhookMessage` from several threads don't take turns. Nor do calls with one `Webhook` in several event loops, because
an `asyncio.Lock` belongs to one loop. Both still read the list first.

## Assumptions

| Assumption | If it is wrong | Checked with the real Discord |
| --- | --- | --- |
| The events of one message or thread keep the order of the changes, if the requests didn't overlap | `AssumptionEventOrder`: the cache can stay wrong. No rule without versions could help | Yes. One after another, the last event was right in 24 of 24 tries with pins and 16 of 16 with edits. With `pin()` and `unpin()` at once it was wrong in 2 of 24, and with an edit of the text too in 3 of 16 |
| No event gets lost while the bot is connected | `AssumptionNoLoss` | No. After a lost connection Discord repeats the missed events |
| A read right after the reply to an edit has that edit | `AssumptionFreshReads`: the next `add` can undo it | Yes, 24 of 24 for tags, 24 of 24 for messages, and 10 of 10 for a server, with its AFK timeout. Not tried with the features of a server: the test server isn't a Community, and Discord refuses `INVITES_DISABLED` there (403, code 50001) |
| The final result of a poll comes as an update of its message | `FinalIgnoredForGood`: the count stays approximate | Yes, 8 of 8, 140 to 1346 ms after the reply to the end of the poll |
| No event tells the number of interested users, and a new scheduled event has none | `LimitInterestedAnyOrder` | Yes. The number is only in the reply to a GET that asks for it, and the creator isn't counted |

## The same pattern elsewhere

Left as it is:

| Place | Why |
| --- | --- |
| `Guild.edit_role_positions`, `clone`, and the methods that create channels, emojis and stickers | They write a reply into the cache. This belongs to the copy of the server as a whole |
| `Member.add_roles` and `remove_roles` | By default they send one request per role. With `atomic=False` they use the cached roles, as documented |
| `Thread.edit(pinned=...)`, `ForumChannel.edit(require_tag=...)`, `Member.edit(bypass_verification=...)`, `Message.edit(suppress=...)` | They send all flags, but this is the only one that the library can change back and forth |
| `move` of channels | It sends the position of every channel. A position only means something relative to the others |
| `AutoModRule.edit`, `Guild.edit_onboarding`, `Thread.edit(applied_tags=...)` | The caller gives the whole list |
| Reactions of a message | Only events change them |

## Properties

| Property | Meaning |
| --- | --- |
| `Settles`, `Converges` (liveness) | When everything has arrived, the cached value is right, and it gets there. |
| `ShownAfterCall` | After a call that changed the value, the cache shows the new one. |
| `OwnEditsKept` | An edit changes nothing that the bot did before and that the edit doesn't mention. |
| `OthersKept` | The same for what others had done when the call began. |
| `CacheSettles` | When everything has arrived, the cached list is right. |
| `EveryCallEnds` (liveness) | No call waits forever for its turn. |
| `FinalResult`, `GetsResult` (liveness) | The cached poll has the exact result and the winner once all has arrived, and it gets there. |
| `StaysFinal` | A finished poll doesn't change. |
| `RunningCount` | While a poll runs, the count is right when all has arrived and the events kept their order. |
| `RightNumber` | A number of interested users that was told once is right when all has arrived. |
| `UnknownIsZero` | Otherwise it is 0. |

Each one is violated in at least one config.

`tests/test_cached_edits_orders.py` takes the same steps with the real library, in every order, for small cases.

## Configs

```
python run_all.py "java -cp tla2tools.jar tlc2.TLC -workers 4"   # all, compared with the expected results
```

With names of configs at the end, it runs only those. These must find no error. The others must find the violation that
`run_all.py` lists, and take a few seconds each. The numbers in the table of assumptions are in
[`discord-behaviour.md`](../discord-behaviour.md#the-order-of-updates).

`OneValueLarge` checks only `Settles`. Its `VIEW` keeps the current value, the values of events in order, the cache,
each call's phase and kind, and both remaining budgets. For a set it also keeps the target and whether a reply
would write. Until the reply is superseded, it matters whether any event suffices or a matching value is needed.
Handling a set keeps its target. Reads never write with both fixes. So two states with this view allow the same
next steps with the same next views, and agree on `Settles`. The other configs still track versions and ignored
replies, which `NeverOlder` and `ShownAfterCall` need.

| Config | Distinct states | Time |
| --- | --- | --- |
| `OneValue` | 49,971 | 7 s |
| `OneValueAlone` | 209 | 2 s |
| `OneValueEdit` | 90,850 | 4 s |
| `OneValueLarge` | 821,942 | 25 s |
| `OneValueNoEvents` | 232 | 1 s |
| `ListEdit` | 42,473 | 18 s |
| `ListEditReplace` | 44,235 | 18 s |
| `ListEditLarge` | 1,366,895 | 15 s |
| `ListEditAnyOrder` | 121,649 | 46 s |
| `ListEditReplaceAnyOrder` | 119,919 | 46 s |
| `PollCount` | 15,368 | 4 s |
| `PollCountAnyOrder` | 27,968 | 5 s |
| `PollCountInOrder` | 113,943 | 4 s |
| `Interested` | 23,832 | 3 s |
| `InterestedAnyOrder` | 15,504 | 3 s |
