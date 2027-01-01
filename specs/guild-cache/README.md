# What the library knows about a server

Discord calls a server a *guild*. When the bot logs in, joins a server, or an outage of a server ends, Discord sends its
whole state in one event, `GUILD_CREATE`, here called the *snapshot*. After that it sends one event per change. The library
keeps the result in a `Guild` object: channels, threads, members and so on. It also has tables for all servers together,
for example for `Client.get_emoji`, and the last 1,000 messages.

Changes during an outage, or while the bot had no session, are never sent. Only the next snapshot has their result. The
library added what was in the snapshot and removed nothing.

Two models in TLA+ describe this. TLC, their checker, tries every order of events within the limits of each config. They
found 14 bugs in commit `426b4a3f`, called "as written" in this folder. The library here has the fixes.

## What each snapshot promises

| Part | Complete? | Source |
| --- | --- | --- |
| channels, roles, emojis, stickers, voice states, stages, scheduled events, sounds | yes | [Guild Create](https://docs.discord.com/developers/events/gateway-events#guild-create) |
| threads | all active ones that the bot can see. An archived thread isn't in it, and isn't in the cache either | the same |
| members | **no**. With the presences intent, servers of up to `large_threshold` (250) members send all, bigger ones those who are online, in voice, or have a role or nickname. Without it, or above 75,000 members, only the bot and who is in voice | [Request Guild Members](https://docs.discord.com/developers/events/gateway-events#request-guild-members) |
| `member_count` | the exact number | Guild Create |

So a channel that isn't in the snapshot is gone. A member who isn't in it may still be there. The library drops such a
member only if the snapshot has as many members as `member_count`, or if an answer to a request for *all* members that was
made after the snapshot doesn't have them. Until then the member is *unconfirmed* (`Guild._unconfirmed`, `open` in the
model), and `Guild.chunked` is `False`.

`GUILD_UPDATE` has only the settings, roles, emojis and stickers. It removes nothing else.

## What is modeled

| Model | What it covers | Code |
| --- | --- | --- |
| `GuildCache.tla` | One server with a channel, a thread, a stage, a scheduled event, an emoji, a user in voice and a cached message. Outages, new sessions with and without shards, removal and return of the bot, and replies to `fetch_guild`. | `Guild._from_snapshot`, `Guild._from_data`, `parse_guild_*`, `parse_channel_*`, `parse_thread_*`, `parse_stage_instance_*`, `_update_message_references` |
| `MemberCache.tla` | Three members: who is there, their roles, names and presence. Another server that shares their users. Incomplete snapshots, requests for all members and late answers, `member_cache_flags`, `chunk_guilds_at_startup` on and off. | `Guild._from_data`, `Guild._confirm_members`, `_guild_needs_chunking`, `parse_guild_member_*`, `parse_presence_update`, `parse_voice_state_update`, `parse_guild_members_chunk` |

How requests for members get lost and are sent again is in [`../ready-chunking`](../ready-chunking). Here a request goes out in
the end, which is an assumption: `WF_vars(AnswerMade)`. For the requests after an outage, which let everything else go first,
`BackgroundGoes` in [`../gateway-limiter`](../gateway-limiter/README.md#messages-in-the-background) checks it.

A handler runs without an `await`, and the events of a server come in order. So a change and its handler are one step.
Only HTTP replies and answers about members are made at one time and arrive at another.

The constant `Fixed` lists the bugs treated as fixed. Empty means commit `426b4a3f`.

## Bugs

Each has a section with its name in `tests/test_guild_cache.py`, whose tests fail without the fix.

| Name | What happens | Property violated |
| --- | --- | --- |
| `Leftovers` | Channels, threads, voice states, stages, scheduled events and sounds that were deleted during an outage stay until the next login. | `CacheMatchesServer`, `EventuallyRight` |
| `GlobalLeftovers` | `Client.get_emoji` and `get_sticker` keep what was deleted during an outage, even after the bot has left the server. | `GlobalMatchesGuild` |
| `RestStores` | The reply to `fetch_guild` puts its emojis into the table of the client. If an emoji was deleted meanwhile, it stays. | `GlobalMatchesGuild` |
| `SecondGuild` | The bot is removed and joins again without hearing of the first. A second `Guild` object replaces the cached one. | `GlobalMatchesGuild`, `MessageGuildIsCached` |
| `Ghosts` | Members who left during an outage stay. If one comes back, `on_member_join` doesn't come and `member_count` is too low. If one left and one joined, `Guild.chunked` is `True` with the wrong members. Who was online stays online. | `GhostsAreKnown`, `ChunkedIsTrue`, `JoinIsHeard`, `CountIsRight`, `RolesAreRight`, `NobodyFalselyOnline`, `MembersSettle` |
| `OldAnswer` | An answer about all members that was made before an outage and arrives after it brings back who has left. | `GhostsAreKnown` |
| `StaleUser` | All `Member` objects of a user share a `User`. If a message kept it alive, then a new member has the old name. | `NamesAreRight` |
| `PartialUser` | A presence update whose user has only the changed fields raises `KeyError`. | `NothingRaises` |
| `StuckLarge` | `Guild.large` stays as it was in the snapshot. A fix that only corrects this makes the library forget to load some servers (`MutantLargeWhenLooking`): `large` can change before the library looks at it. | `LargeIsRight` |
| `ReplacedObjects` | A snapshot, `THREAD_LIST_SYNC`, and `THREAD_CREATE` for a thread that is known put new objects into the cache. Messages have the old ones, which no longer change. If `THREAD_CREATE` came last and without the bot's membership, `Thread.me` would be lost, too. The real Discord sends the membership. | `MessageFollows`, `ThreadSelfIsTrue` |
| `SelfInThread` | `Thread.me` stays when the bot leaves a thread, and isn't set by `THREAD_LIST_SYNC`. | `ThreadSelfIsTrue` |
| `OldGuild` | After a new session of a shard, cached messages have a partial channel, and an author from the old `Guild`. Messages of a server that the bot is no longer in stay. | `MessageFollows`, `AuthorGuildIsCached`, `MessageGuildIsCached` |
| `StageLink` | `StageInstance.scheduled_event` keeps what it was when it was first read. | `StageLinkIsTrue` |
| `EmptyVoiceState` | A second "has left voice" creates a voice state without a channel, and the next one removes it. | `OnlyVoiceHasEntry` |

## Choices

- **Nobody is told what an outage has removed.** There is no `on_guild_channel_delete` or `on_member_remove`, as after a new
  login.
- **Who isn't in the snapshot is shown as offline.** With the presences intent, members who are online are in it. Above
  75,000 members they aren't, and nobody knows.
- **The bot itself is shown with the presence that it has sent.** Discord sent only
  [that of the login, if any](../discord-behaviour.md#presence), which can be replaced already. So it is always online in this model. How the library
  knows that presence is in [`../gateway-limiter`](../gateway-limiter/README.md#changes-of-the-presence).
- **With only the voice flag, members who aren't in voice leave the cache** with the snapshot, as they do when they leave voice.
- **The library asks for all members after an outage** if the snapshot didn't have them, also if their number is the same.
  `MutantChunkedByCount` shows why the number isn't enough.
- **These requests let everything else go first.** Each shard sends one at a time. They use at most half of the sends of a
  minute, and only what the bot itself leaves free. One that has waited for a minute takes its turn anyway
  ([`../gateway-limiter`](../gateway-limiter/README.md#messages-in-the-background)). `on_guild_available` doesn't wait for them.
  A server that arrives for the first time is loaded as before.
- **Whether a server has to be loaded depends on its snapshot**: on whether that had as many members as `member_count`. After a
  new session there are events between the snapshot and the decision (`Look` in the model).
- **An answer never undoes a name that an event brought first** (`MutantAnswerUndoesName`), also if that event was about
  another server with the same user (`MutantForgetsElsewhere`).

## Limits

- A `User` that isn't a cached member anywhere but is kept alive, for example by a message, keeps its old name when it comes in
  the answer to a request for members. A join, a snapshot and an update bring the name up to date.
- Names and roles of members who aren't cached can be out of date in an answer. That is a limit of `../ready-chunking`.
- `Guild.create_custom_emoji` and `create_sticker` put their result into the table of the client before the event comes. If it is
  deleted before the reply arrives, it stays there.
- A thread leaves the cache when it is archived. If it is taken out of the archive, it is a new `Thread`, and messages keep the
  old one.
- An answer to `query_members(cache=True)` that arrives after an outage isn't cached, because it may be from before. Its caller
  still gets it.
- After a new session, role mentions and replied-to messages in cached messages keep the old objects.
- Two answers of different servers can have different names of a user. If the older one comes last, its name stays until the event
  about the change arrives.

## Running it

`python mkcfg.py` writes the configs. `python run_all.py "<command that runs TLC>"` runs them all and compares each with its
first line. Configs with the name of a bug have every fix but that one, and must fail. `Mutant*` have a wrong fix.

"Never taken" lists actions that a config switches off. Every action is taken in some config without an error, except
`AnswerAgain`: only the code without the fix of `OldAnswer` has that step.

`tests/test_guild_cache_model.py` takes every step of the seven `Walk*` configs with the real library and compares the
caches after each. Their states are in `walks/`. After a change of a model, dump each with `-dump dot,actionlabels` and run
`python graph.py NAME.dot`.
