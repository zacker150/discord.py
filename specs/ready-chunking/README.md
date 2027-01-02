# Ready state and member chunking

A TLA+ model of how the library decides that a bot is "ready", and how it loads the members of a guild. TLC, the TLA+
model checker, tries every order in which Discord, the library's tasks and the bot's own code can act.

The model finds 16 bugs in the library at commit `6a4a72e4`. Each was reproduced with the real library. With the fixes
described [below](#fixes), TLC finds no error within the limits listed under [Results](#results).

Five more came up later: `QueuesKept`, `CloseWaits`, `ReaderGone`, `StoppedShard` and `HeldQuery`. The library here has all of these fixes.

## How it works

- After login, Discord sends **READY** with a list of guilds, all marked unavailable. One **GUILD_CREATE** per guild follows.
- A **ready task** (`_delay_ready`, or `_delay_shard_ready` per shard) takes the guilds from a queue. After 2 seconds
  without a new guild it stops collecting. Then it waits for the members it asked for, announces each guild, and
  dispatches `on_ready`. `Client._ready` is set at that moment, which ends `wait_until_ready()`.
- With shards, one more task waits for all the shards' ready tasks. It dispatches `on_ready`.
- Loading all members of a guild is called **chunking**: the library sends a request, and the answer comes in one or more
  GUILD_MEMBERS_CHUNK events. Open requests are kept in `_chunk_requests`. Several callers of `Guild.chunk()` share one.
- After `on_ready`, a guild that arrives gets its own small task, `_chunk_and_dispatch`. This isn't so for one that was
  loaded before an outage: it is announced at once, and its request waits until the others leave room. See
  [`../guild-cache`](../guild-cache).
- When a connection is lost, the session is either **resumed** (RESUMED, no new READY) or replaced (a new READY).

## What is modeled

One module, `ReadyChunking.tla`, covers `ConnectionState` (`Sharded = FALSE`) and `AutoShardedConnectionState` (`TRUE`).

| Part of the model | Code in `discord/` |
| --- | --- |
| `ReadyEvent`, `GuildCreate`, `GuildDown`, `GuildGone`, `LastChunk`, `Resumed` | the `parse_*` functions in `state.py` |
| `Refuse`, `ConnectionDies` | what Discord and the network do: RATE_LIMITED, and a connection that swallows requests |
| `SendWritten`, `OwnedSendFails`, `SendAgainNow`, `...SendReturns`, `...SendRaises` | `chunker`, `request_chunks` |
| `LateSend` | the message of a query that has ended, when the send limit lets it go. Only without the fix `HeldQuery` |
| `UserCall`, `UserStops`, `UserFinishes` | `Guild.chunk()`, `Guild.query_members()`, their cancellation and timeouts |
| `Ev...` | `_chunk_and_dispatch` |
| `Rt...` | `_delay_ready` (unsharded), `_delay_shard_ready` |
| `Agg...` | `_delay_ready` (sharded) |
| `CloseStarts`, `CloseEnds`, `Reopen` | `Client.close()` and `AutoShardedClient.close()`, which wait until the sockets are closed, then `Client.clear()` |
| `BotCloseStarts`, `CogsUnloaded` | `Bot.close()`, which unloads the cogs before it calls `Client.close()` |
| `GatewayEnds`, `LossNoticed` | `connect()` ends, by a fatal close code or because `run()` cancels it on Ctrl+C. Shards are still read until they lose their connection, but not connected again |
| `ShardStops` | `ShardInfo.disconnect()`. A `ReadyEvent` of that shard then means that the bot has connected it again |

The callers in `Hooks` are calls of `chunk()` that a cleanup waits for: `cog_unload` during `Bot.close()`, or
`Translator.unload` during `Client.close()`. So closing waits for them, and they may wait for the end of closing.

Everything runs on one event loop thread, so an action is the Python between two `await`s that really suspend. The
constant `Fixed` names the bugs that are treated as fixed: `{}` is the library at commit `6a4a72e4`, which has them all.

## Properties

| Property | In plain words |
| --- | --- |
| `GuildEventsAreTrue` | `on_guild_available` and `on_guild_join` say what really happened, never name a removed guild, and have the `Guild` object that is in the cache. |
| `ReadyIsNotEarly` | `on_ready` comes only after every shard's latest READY was worked through. |
| `OneReadyTask` | A shard never has two ready tasks that both go on. |
| `NotReadyWhenClosed` | A closed client isn't ready. `on_ready` and `on_shard_ready` don't come once `close()` was called. |
| `NoEventAfterClose` | Once `close()` was called, no guild is announced. |
| `CacheMatchesDiscord` | The cache holds exactly the guilds that the bot is in. |
| `NoRequestFromOldSession` | A new session doesn't keep member requests of the old one. |
| `NoRequestForRemovedGuild` | No member request stays open for a guild that the bot left. |
| `NoRequestWithoutSend` | No open request has a send that was given up. |
| `NoQueryLeft` | `query_members()` leaves nothing in `_member_queries`. |
| `NoLateSend` | A query that has ended isn't sent any more. |
| `NoOrphan` | Nobody waits for a future that nothing can resolve. |
| `NoOldQueue` | A closed client keeps no queue of guilds for the ready task, and neither does a reopened one before its READY. |
| `CacheIsHonored` | `chunk(cache=True)` caches the members, also if it joins a request without caching. |
| `ClientBecomesReady` (liveness) | Once every shard had a READY, `wait_until_ready()` ends, unless the client is closed. |
| `SessionBecomesReady` (liveness) | Every READY leads to `on_ready` or `on_shard_ready`, unless a newer READY replaces it. |
| `GuildsAreAnnounced` (liveness) | Every GUILD_CREATE leads to an event, unless the guild goes away or a new session starts. |
| `CallsEnd` (liveness) | `chunk()` and `query_members()` end, unless the guild stays unavailable. Once the client closes or nobody reads the connection, they end even then. |
| `CloseReturns` (liveness) | `close()` ends, although it waits for cleanups that wait for members. One in `cog_unload` may wait as long as the guild is unavailable, if the client is connected. |
| `MembersArrive` (liveness) | If the library asked for the members of a guild, they arrive, unless the guild goes away. So an announced guild has its members or will get them. |

Every run is finite, because READYs, guild changes, faults and callers are limited in number. So "forever" means: nothing
is left that has to happen. The `Rest...` invariants say the six liveness properties in that way, which TLC checks much
faster. `Liveness.cfg` and `LivenessShards.cfg` check the real temporal formulas on smaller cases.

Liveness needs assumptions about what surely happens. The model assumes that tasks run, timers fire, and a send returns or
raises. It assumes that Discord answers a request it received while the connection and the guild are up, and that a dead
connection is noticed and then resumed or replaced, as long as `connect()` runs and `close()` wasn't called. A send that raises means a lost connection too. It assumes nothing
about when faults, `close()` or user calls happen.

## Bugs

"Severity" is about a bot in production. Lines refer to commit 6a4a72e4. Each bug has a config with its own name, which
fixes all other bugs and fails with the property given here (for a liveness property, with its `Rest...` form).

| Bug | What happens | Where in `discord/` | Trigger | Property | Severity |
| --- | --- | --- | --- | --- | --- |
| `NoAnswer` | `chunk()` waits forever, and so does every later `chunk()` for that guild. At startup, the guild never gets its members. | `state.py:679`, `1277-1287`, `1987` | The request is lost with a connection that is then resumed; or Discord refuses it with RATE_LIMITED, for example because the bot restarted within 30 s; or an outage swallows it. | `CallsEnd` | high |
| `GatherCancel` | The other shards' ready tasks are cancelled. They never dispatch `on_shard_ready`, and their guild events go into a queue that nobody reads. | `state.py:1890`, `1947` | One shard gets a second READY before `on_ready`. | `SessionBecomesReady` | high |
| `SendKillsReady` | The ready task dies. `on_ready` never comes, no guild event ever again, and the guild never gets its members. | `state.py:618`, `1912` | A member request fails to send, and the session is then resumed. | `ClientBecomesReady` | high |
| `LateGuild` | The guild is dropped: no event, no members. | `state.py:613-641`, `1907-1935` | A guild arrives while the ready task waits for members. Since Python 3.12 also in the instant when the 2 s run out. | `GuildsAreAnnounced` | high |
| `ShardClear` | Callers of `chunk()` wait forever, and the new session never asks for the members. | `state.py:1951-1953` | A shard gets a new session after `on_ready`, while a request is open. | `NoRequestFromOldSession` | high |
| `WrongEvent` | `on_guild_join` for a guild that went down, `on_guild_available` for one the bot just joined or was removed from. An event can have the `Guild` object of an old session, or `on_guild_join` is lost with that session. | `state.py:621-637`, `1301`, `1915-1931`, `1955` | A guild changes while its members load, or a new session starts meanwhile, or the bot joins one before `on_ready`. | `GuildEventsAreTrue` | medium |
| `OwnedSend` | Everybody who joined the request waits forever, and so do later callers. It was never sent. | `state.py:1279-1283` | The first caller's send fails, or that caller is cancelled while the send limit holds it back. | `CallsEnd` | medium |
| `LostWakeup` | `chunk()` waits forever and `query_members()` for 30 s, for an answer that already came. | `state.py:145-161`, `598-601`, `1283-1287` | The answer comes before the send returns, because the send waits for room in a full buffer. | `CallsEnd` | medium |
| `Evicted` | `chunk()` waits forever. | `state.py:1345-1365`, `1431` | The bot is removed from the guild meanwhile. | `CallsEnd` | medium |
| `SwallowedCancel` | The old ready task goes on next to the new one. `on_ready` comes early and twice. | `state.py:613`, `630`, `1907`, `1924` | Python 3.11 and older only: a second READY while guilds or members arrive. | `ReadyIsNotEarly` | medium (none on 3.12+) |
| `TaskRef` | `on_ready` comes early, and then again or never again. | `state.py:652` | Three READYs before `on_ready`. | `ReadyIsNotEarly` | low |
| `SendKillsEvent` | `on_guild_join` or `on_guild_available` is lost, and the guild never gets its members. | `state.py:1296` | The member request of a new guild fails to send. | `GuildsAreAnnounced` | medium |
| `Phantom` | `client.guilds` keeps guilds that the bot isn't in. | `state.py:1972` | With shards: the bot is removed while the shard is offline, and a new READY follows. | `CacheMatchesDiscord` | medium |
| `Closing` | The client becomes ready after `close()`, also after `clear()` and a new login that had no READY. `AutoShardedClient.is_ready()` stays true after `close()`. `chunk()` waits forever, and guild events come after the end. `on_ready` can come while `close()` runs. | `client.py:804-815`, `shard.py:551-560` | `close()` while the ready task, a guild task or a caller waits. | `NotReadyWhenClosed` | medium |
| `QueryLeak` | The request stays in `_chunk_requests` until the next READY. | `state.py:593-604` | `query_members()` times out, fails or is cancelled. | `NoQueryLeft` | low |
| `CacheIgnored` | The members aren't cached. | `state.py:1277-1282` | `chunk(cache=True)` joins a request of `chunk(cache=False)`, with the joined-member cache off. | `CacheIsHonored` | low |
| `QueuesKept` | The memory of guilds isn't freed after `close()` and `clear()`, until the next READY of the client or of that shard. | `ConnectionState.stop` | `close()` while guilds wait for the ready task. Loading the members of many large guilds takes minutes, because of the limit on sending. | `NoOldQueue` | low |
| `CloseWaits` | `close()` never returns, and neither does `start()` or a second `close()`. | `Client.close`, `AutoShardedClient.close` | `Translator.unload` waits for `chunk()`, and the answer doesn't come: the connection is lost after `close()` was called, or the guild is unavailable. Only the last step of `close()` ended the request. | `CloseReturns` | low: few translators do this |
| `ReaderGone` | `Bot.close()` never returns, so the process stays until it is killed. | `Client.connect`, `AutoShardedClient.connect` | A cog waits for `chunk()` in `cog_unload` after Ctrl+C or a fatal close code. Nobody reads the connection any more. With shards, after Ctrl+C only if the shard loses its connection meanwhile. | `CloseReturns` | high for bots with such a cog |
| `StoppedShard` | `chunk()` waits until the bot connects the shard again or closes, and so does every later `chunk()` for that guild. | `Shard.disconnect` | The bot calls `ShardInfo.disconnect()` while a request of that shard is open. | `CallsEnd` | low: few bots disconnect a shard |
| `HeldQuery` | The query is sent up to a minute after its guild was removed, and only then its caller gets the `TimeoutError`. After `close()` the caller gets a `ConnectionResetError` instead, also that late. | `ConnectionState.query_members` | The send limit holds a `query_members()` while its request ends. | `NoLateSend` | low: the bot must have sent 110 messages within a minute |

The last five were found later, so their places are those in the library here. The config of `QueuesKept` leaves out everything
but `close()`. `ReaderGoneShards` is `ReaderGone` with two shards.

`ClosingReopened.cfg` shows the second half of `Closing`: `clear()` and a new login.

## Fixes

This is what each name in `Fixed` stands for.

| Bug | Fix |
| --- | --- |
| `NoAnswer` | Send the request again when Discord gives a reason to. RATE_LIMITED: after its `retry_after`. RESUMED, or the end of a guild's outage: 30 s after the last send was written, even if it hasn't returned yet. That is Discord's limit for such requests. An answer that comes before that still counts. Neither of them shortens the wait after a RATE_LIMITED. There is no other timer. |
| `GatherCancel` | `asyncio.wait` instead of `asyncio.gather`. It doesn't cancel the tasks it waits for. |
| `SendKillsReady`, `SendKillsEvent` | If the library itself needs the members, a request that failed to send stays registered, and the RESUMED sends it again. A later `chunk()` sends it at once. Only callers of `chunk()` get the error. |
| `LateGuild` | When the 2 s run out, take a guild that is in the queue anyway. If there is none, delete the queue right there, so that later guilds are handled as usual. |
| `ShardClear` | Always end the shard's old requests on READY. |
| `WrongEvent` | Remember each guild that the bot joined until `on_guild_join`, also if a new session starts. Dispatch an event only for the `Guild` object that is in the cache. Start each READY with a new queue. |
| `OwnedSend` | The send runs in a task of the request, not of the first caller. If it fails, every caller gets the error. |
| `LostWakeup` | A request remembers that it has ended. |
| `Evicted` | End the guild's requests when the bot is removed, and start none after that. |
| `SwallowedCancel` | `asyncio.wait` for the members. After a guild was taken from the queue, check that this task is still the current one. |
| `TaskRef` | A ready task clears `_ready_task` only if that is itself. |
| `Phantom` | On READY, remove the shard's guilds before adding the listed ones. |
| `Closing` | Dispatch no guild event, `on_ready` or `on_shard_ready` once `close()` was called. After the sockets are closed: cancel and forget the ready tasks, end all requests, clear `_ready`. `clear()` ends requests too. |
| `QueuesKept` | Forget the queues together with the ready tasks. |
| `CloseWaits` | End all requests when `close()` starts, before any cleanup. Until the sockets are closed, a new one ends at once. After that its send raises, as before. |
| `ReaderGone` | The same when `connect()` ends, before it closes the client itself. With shards only for those that nobody reads, and for the others when they lose their connection. |
| `StoppedShard` | End the shard's requests when the bot disconnects it. Later ones raise, as on any closed connection. Once the shard has a new session, they work again. |
| `HeldQuery` | The send of a query belongs to its request too, so the end of the request cancels it. The 30 s still start when it is sent. |
| `QueryLeak` | `finally: self._chunk_requests.pop(...)`. |
| `CacheIgnored` | Turn on caching for the shared request, and cache what already arrived. Until then, keep that up to date when a member joins, leaves or changes, also if another copy of it is cached. A chunk never replaces a member that the request already has, and never brings back one who left since the request was sent. |

It isn't enough to log a failed send and go on. The bot becomes ready, but the guild never gets its members. TLC then
finds an error in `Faults.cfg`: `RestMembers` fails.

A guild counts as joined if GUILD_CREATE doesn't say `unavailable: false` and the guild isn't cached. READY lists every
guild the bot is in, so a guild from READY is never mistaken for a new one, whatever Discord puts in that field. If the bot
joins a guild and a new session starts before `on_guild_join`, READY lists the guild too. The event then comes with the
GUILD_CREATE of the new session. Dropping it would be wrong: the bot would never hear that it joined the guild.

## The library with the fixes

These tests in `tests/` run the real library:

- `test_state_ready.py` tests the ready tasks, guild events and `close()`.
- `test_state_chunking.py` tests member requests. `test_close_ends_in_every_order` closes a bot after every order of up to
  three of: a request, a query, a full send limit, a lost connection, Ctrl+C and a disconnected shard. It checks
  `CloseReturns` and `CallsEnd`.
- `test_state_members.py` tests what `chunk()` and the cache have for a member, for every order of up to 5 different events.
- `test_state_end_to_end.py` logs clients in to a fake Discord on 127.0.0.1.

The first three use the real client, state, `DiscordWebSocket` and send limit. Only the socket and the clock are fake
(`tests/fakes`).

### Behavior that differs from `6a4a72e4`

- With shards, `on_ready` comes even if a shard's ready task failed.
- A guild that arrives while others load their members is announced at once, so possibly before `on_ready`.
- `chunk()` raises the error of a failed send for every caller, not only the first. The others used to wait forever.
- `chunk()` can take up to 30 s longer after a RESUMED, and `retry_after` longer after a RATE_LIMITED. It used to never end.
- If the connection is lost as the library requests the members of a guild, they come after the RESUMED. If that takes
  too long (5 s or more, as for any answer), the guild is announced before that.
- `on_guild_join` also comes for a guild that is joined before `on_ready`. That used to be `on_guild_available`.
- If a new session starts before `on_guild_join`, the event comes in the new session, with the new `Guild` object. It used
  to come with the old one, or `on_guild_available` came instead.
- If a guild goes down or is left while its members load, `on_guild_available` doesn't come. `on_guild_join` still comes
  for a guild that goes down, if the bot has just joined it.
- With shards, a guild that a new READY doesn't list leaves the cache. As without shards, `on_guild_remove` doesn't come.
- `chunk()` returns what has arrived so far if the bot is removed from the guild.
- `chunk()` returns what has arrived so far if the client is closed. That is at the start of `close()`, so an answer that
  comes while the client closes doesn't count any more. A call during `close()` returns nothing.
- The same if `connect()` has ended and nobody reads the connection, or if the bot disconnects the shard.
- `AutoShardedClient.is_ready()` is false after `close()`, like `Client.is_ready()`.
- No guild event, `on_ready` or `on_shard_ready` comes once `close()` was called.
- `chunk()` doesn't return members that left while the rest of the answer was still to come. It returns those that joined
  meanwhile, and all of them with the changes since they arrived.
- `query_members()` doesn't return or cache a member who left before the answer came.

### Known limits

- **No signal, no retry.** If Discord drops a request on a healthy connection, for a guild that is up, without
  RATE_LIMITED, nothing tells the library. `chunk()` then waits until the session, the guild or the client changes. Nobody
  has observed this. A caller can use `asyncio.wait_for`.
- **An unavailable guild.** `chunk()` for a guild in an outage may wait until the guild is back.
- **A connection that is down.** `chunk()` raises the connection's error if its request is due while no connection is open.
- **Closing a connected bot.** `Bot.close()` waits for a `cog_unload` that waits for the members of a guild in an outage, or for a
  request that Discord dropped. If the connection is lost meanwhile, it also waits for the next one, with the pause before it.
  The client doesn't count as closed then. A second `close()` ends that.
- **Slow answers.** If an answer takes longer than 30 s and the session is resumed meanwhile, the request starts over.
- **`query_members()`** isn't sent again. It keeps its 30 s timeout, and raises the same error at once if the request ends
  before the whole answer has arrived.
- **Changes of unknown members.** A change that comes before the member does is dropped, so if Discord made the chunk before
  that change, the member has the old details until the next event.
- **Many guilds.** With shards, each READY goes through the IDs of all cached guilds. It takes about 0.1 s longer for
  400,000 guilds in one process.

## Looked like bugs, but aren't

- A READY ends `chunk()` with the members that arrived so far, maybe none. That is a deliberate change (issue 9571).
- `is_ready()` stays true during a later READY, while the cache fills again. It means that the client was ready once since
  it was opened. After the first `on_ready`, a single shard's new session leads to `on_shard_ready` only.
- `wait_until_ready()` keeps waiting after `close()`. `Client.clear()` can open the client again.
- `on_ready` can come more than once. The documentation says so.
- Chunks that arrive after the ready task's own timeout (5 s or more) still count. The request stays open.
- A guild that goes down and comes back while its members load is announced twice, once for each GUILD_CREATE.

## Results

With all fixes, TLC finds no error and every search is complete. "Change" means that a guild goes down, is left or is
joined. "Fault" means that a connection dies or Discord refuses a request. "Guild task" means a `_chunk_and_dispatch`. TLC
ran with 4 workers. The times of the configs that close the client are from a busy computer.

| Config | Limits | States generated | Distinct | Time |
| --- | --- | --- | --- | --- |
| `ReadyChunking` | 2 callers, 2 READYs, 1 guild task, 1 change, close | 2,557,415 | 330,629 | 2 min 41 s |
| `Faults` | 2 callers, 1 READY, 1 change, 2 faults | 274,647 | 41,672 | 7 s |
| `Queries` | 1 caller, 1 query, 2 READYs, 1 change, 1 fault | 1,347,770 | 169,271 | 23 s |
| `Caching` | 2 callers, one with `cache=True`, 2 READYs, 1 change, 1 fault | 1,568,650 | 222,856 | 22 s |
| `Restarts` | 3 READYs, 1 guild task, 2 changes | 264,440 | 51,158 | 8 s |
| `Reopened` | 1 caller, 2 READYs, 1 guild task, 1 change, close and reopen | 759,266 | 129,695 | 1 min 57 s |
| `OldPython` | as `Reopened`, on Python 3.11 and older | 759,266 | 129,695 | 1 min 40 s |
| `TwoGuilds` | 2 guilds, 2 READYs, 1 guild task, 1 change | 501,183 | 109,457 | 14 s |
| `Larger` | 1 caller, 2 READYs, 2 guild tasks, 2 changes, 2 faults | 27,079,555 | 3,697,741 | 5 min 20 s |
| `OneShard` | sharded: 1 caller, 3 READYs, 1 guild task, close and reopen | 3,795,716 | 493,681 | 2 min 49 s |
| `TwoShards` | 2 shards with 1 guild each, 3 READYs, close | 329,735 | 71,861 | 42 s |
| `TwoShardsReopened` | 2 shards, 1 guild, 4 READYs, close and reopen | 869,416 | 177,239 | 2 min 1 s |
| `LargerShards` | 2 shards with 1 guild each, 3 READYs, 1 change, 1 fault | 6,691,553 | 1,098,713 | 2 min 12 s |
| `Liveness` | temporal formulas: 1 caller, 1 READY, 1 guild task, 1 change, 1 fault | 52,629 | 10,626 | 8 s |
| `LivenessShards` | temporal formulas: 2 shards, 1 guild, 2 READYs, 1 fault | 7,238 | 2,063 | 5 s |
| `Cleanups` | `chunk()` in `cog_unload` and another caller, 1 READY, 1 guild task, 1 change, 1 fault, close, `connect()` ends | 3,105,791 | 405,442 | 2 min 52 s |
| `CleanupsShards` | `chunk()` in `cog_unload`, 2 shards with 1 guild each, 2 READYs, 1 fault, close, `connect()` ends | 14,669,476 | 1,969,194 | 7 min 25 s |
| `CleanupsReopened` | `chunk()` in `cog_unload`, 2 READYs, 1 fault, close and reopen, `connect()` ends | 122,030 | 21,597 | 12 s |
| `CleanupsLive` | temporal formulas: `chunk()` in `cog_unload`, 1 READY, 1 change, 1 fault, close, `connect()` ends | 112,132 | 19,150 | 57 s |
| `Stops` | sharded: 1 caller, 1 query, 2 READYs, 1 guild task, 1 fault, close, the bot disconnects the shard | 23,792,501 | 2,497,098 | 7 min 28 s |
| `QueriesClosed` | 1 query, 2 READYs, 1 change, 1 fault, close and reopen, `connect()` ends | 437,459 | 70,064 | 40 s |

`OldPython` with all fixes is the same search as `Reopened`, because the model has no ignored cancellations once
`SwallowedCancel` is fixed. In the library, an old ready task still ignores its cancellation there, takes one guild from its
queue and then ends itself. Only a test covers that.

The config of each bug fails with the property from the table above. `ClosingReopened` fails with `ReadyIsNotEarly`.
`AsWritten` and `AsWrittenShards` have no fix and fail too. Which property they hit first depends on the number of workers.

Every property fails in some config. For those that no bug config shows, there are the `Fails_...` configs. Each is named
after its property and has no fix. The six temporal formulas are among them. This is about `ReadyChunking.tla`; the voice configs have their own section.

Every action happens in some config. `EvSendRaises`, `RtSendRaises` and `AggFails` happen only without the fixes, which
make them impossible. The two `CoverageAsWritten...` configs show them.

## Voice calls and new sessions

`VoiceSessions.tla` extends `ReadyChunking.tla`. Every step of that model now also says what it does to the voice call of
each guild. This covers two bugs:

- READY emptied `_voice_clients`, the list by which the library knows its voice clients. A call that ran at that moment was
  orphaned.
- `close()` disconnects the voice clients that are in the list when it begins (`sweep` in the model), and then waits for other
  things. A call that began during that stayed, and `clear()` orphaned it. `RefusesJoins` is the fix: `connect()` raises once
  `close()` was called. On a client that is closed already no call could begin, and `connect()` raised an aiohttp error.

When a session ends, Discord takes the bot out of voice. The new session has no event that says so. This was measured with
the real Discord. `KeepsVoice` and `ByShard` are the fix:

- READY keeps the list and marks the calls of its own shard's guilds as lost. A call without `reconnect=True` ends at
  READY. The others join again once such a guild is there. In the model, both kinds go on when the guild is there. So it also
  allows a call without `reconnect=True` to be there for longer than it is.
- A call also ends if its guild isn't in the new session.

| Property | In plain words |
| --- | --- |
| `NoVoiceOrphan` | Every voice client that isn't finished is in the list, so it gets events and `close()` ends it. |
| `NoDeadCall` | The library never takes a call for running that Discord has ended. |
| `OthersKeepTheirCall` | The READY of one shard leaves the calls of the other shards alone. |
| `ClosedMeansNoVoice` | A closed client has no voice client left. |
| `CallsComeBack` (liveness) | A lost call comes back or ends, unless its guild stays unavailable. |
| `EndsForAReason` | A call with `reconnect=True` only ends through `disconnect()`, `close()` or a removed guild. |

| Config | Limits | Result | Distinct | Time |
| --- | --- | --- | --- | --- |
| `VoiceSessions` | 1 guild, 3 READYs, 2 calls, 1 change, 1 fault, close | no error | 104,829 | 34 s, on a busy computer |
| `VoiceReopened` | the same, and then `clear()` and a new login | no error | 154,167 | 50 s, on a busy computer |
| `VoiceSessionsShards` | 2 shards with 1 guild each, 3 READYs, 2 calls, close | no error | 1,312,437 | 16 min, on a busy computer |
| `VoiceForgotten` | without the fix | `NoVoiceOrphan` fails | | |
| `VoiceForgottenClosed` | without the fix | `ClosedMeansNoVoice` fails | | |
| `VoiceForgottenShards` | without the fix, 2 shards | `NoDeadCall` fails | | |
| `VoiceEveryShard` | each READY marks the calls of all shards | `OthersKeepTheirCall` fails | | |
| `VoiceNeverBack` | each READY marks the calls of all shards | `CallsComeBack` fails | | |
| `VoiceLateJoin` | a call can begin while the client closes | `ClosedMeansNoVoice` fails | | |
| `VoiceLateJoinReopened` | the same, and then `clear()` and a new login | `NoVoiceOrphan` fails | | |

No config breaks `EndsForAReason`. It does fail if `reconnect=False` is taken out of its reasons.

`VoiceCleared.tla` extends `VoiceSessions.tla`. It drops two things that the model above takes for granted: that the cache has
every guild that the bot is in, and that a disconnect takes one step. `Client.clear()` empties the cache of a client that may
still be connected, and a `disconnect()` waits for up to a minute if the client may not send.

- `FindsCalls`: the library finds the voice client of an event although the guild isn't cached. Without that, a client that was
  kicked, or whose guild is gone, is never told. This is the bug `cleared` of [the voice client](../voice-client-api/README.md).
- `CloseTakesOver`: `close()` ends a client although its `disconnect()` still waits. This is the bug `overlap` there.

| Config | Limits | Result | Distinct |
| --- | --- | --- | --- |
| `VoiceCleared` | as `VoiceSessions`, with one `clear()`, kicks and slow disconnects | no error | 519,687 |
| `VoiceClearedDead` | without `FindsCalls` | `NoDeadCall` fails | about 1,000 |
| `VoiceClearedStuck` | without `FindsCalls` | `CallsComeBack` fails | about 600,000 |
| `VoiceCloseWaits` | without `CloseTakesOver` | `ClosedMeansNoVoice` fails | about 2,500 |

A call is one step here: joining, the voice server and the audio are left out. The model of
[the voice client](../voice-client-api/README.md) has the steps of joining, moving and leaving, for one guild.
`tests/test_voice_new_session.py` tests all of it with the real library.

## How to run

From this directory, with Java, Python and `tla2tools.jar`:

```
java -XX:+UseParallelGC -cp tla2tools.jar tlc2.TLC -lncheck final -coverage 1 -config ReadyChunking.cfg ReadyChunking.tla

python run_all.py "java -XX:+UseParallelGC -cp tla2tools.jar tlc2.TLC -workers 4"    # all configs, compared with what is expected
```

## Assumptions that TLC doesn't check

- Discord replays missed events before RESUMED, and allows one request for all members per guild every 30 s, else it sends
  RATE_LIMITED. That is what its documentation says. No real server was contacted.
- Nobody has observed whether an outage swallows a request. The fix for `NoAnswer` only sends it again if no answer
  came.
- Discord's documentation doesn't say whether a chunk can be older than an event that came before it. The library allows
  for that.
- An answer's chunks arrive in order on one connection. So a lost chunk means that the rest of the answer is lost too.
- The numbers of guilds, callers, READYs and faults are small. Requests of different guilds don't affect each other, one
  guild per shard is enough for the shards, and two callers are enough for "the first one" and "somebody who joins".
  Three READYs are needed for `TaskRef`; a fourth is used after reopening.

## Left out

- The contents of guilds and members, and members that join, leave or change while a guild loads.
  `test_state_members.py` tests the members.
- The length of timers. A timeout can fire at any time, so the model allows more orders than the real clock does. So TLC
  doesn't check that a guild is asked at most once in 30 s, or that the wait after a RATE_LIMITED is kept.
- The send limit itself ([a model of its own](../gateway-limiter/README.md)) and the order of sends. A send takes any time, then succeeds or raises.
- A request sent on the new connection before its RESUMED. The fix for `NoAnswer` doesn't send it again.
- The socket, the reconnect loop and the shard supervisor. Other models cover them.
- Two calls of `clear()`, and `clear()` while `close()` still runs.
