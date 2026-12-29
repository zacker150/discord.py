# Ready state and member chunking

A TLA+ model of how the library decides that a bot is "ready", and how it loads the members of a guild. TLC, the TLA+
model checker, tries every order in which Discord, the library's tasks and the bot's own code can act.

The model finds 16 bugs. All of them also happen in the real library. With all of them fixed, TLC finds no error within
the limits listed under [Results](#results). `repro/proposed_fixes.patch` contains the fixes as Python.

## How it works

- After login, Discord sends **READY** with a list of guilds, all marked unavailable. One **GUILD_CREATE** per guild follows.
- A **ready task** (`_delay_ready`, or `_delay_shard_ready` per shard) takes the guilds from a queue. After 2 seconds
  without a new guild it stops collecting. Then it waits for the members it asked for, announces each guild, and
  dispatches `on_ready`. `Client._ready` is set at that moment, which ends `wait_until_ready()`.
- With shards, one more task waits for all the shards' ready tasks. It dispatches `on_ready`.
- Loading all members of a guild is called **chunking**: the library sends a request, and the answer comes in one or more
  GUILD_MEMBERS_CHUNK events. Open requests are kept in `_chunk_requests`. Several callers of `Guild.chunk()` share one.
- After `on_ready`, a guild that arrives gets its own small task, `_chunk_and_dispatch`.
- When a connection is lost, the session is either **resumed** (RESUMED, no new READY) or replaced (a new READY).

## What is modeled

One module, `ReadyChunking.tla`, covers `ConnectionState` (`Sharded = FALSE`) and `AutoShardedConnectionState` (`TRUE`).

| Part of the model | Code in `discord/` |
| --- | --- |
| `ReadyEvent`, `GuildCreate`, `GuildDown`, `GuildGone`, `LastChunk`, `Resumed` | the `parse_*` functions in `state.py` |
| `Refuse`, `ConnectionDies` | what Discord and the network do: RATE_LIMITED, and a connection that swallows requests |
| `SendWritten`, `OwnedSendFails`, `SendAgainNow`, `...SendReturns`, `...SendRaises` | `chunker`, `request_chunks` |
| `UserCall`, `UserStops`, `UserFinishes` | `Guild.chunk()`, `Guild.query_members()`, their cancellation and timeouts |
| `Ev...` | `_chunk_and_dispatch` |
| `Rt...` | `_delay_ready` (unsharded), `_delay_shard_ready` |
| `Agg...` | `_delay_ready` (sharded) |
| `Close`, `Reopen` | the end of `Client.close()` and `AutoShardedClient.close()`, then `Client.clear()` |

Everything runs on one event loop thread, so an action is the Python between two `await`s that really suspend. The
constant `Fixed` names the bugs that are treated as fixed: `{}` is the current code, all names is the proposed code.

## Properties

| Property | In plain words |
| --- | --- |
| `GuildEventsAreTrue` | `on_guild_available` and `on_guild_join` say what really happened, and never name a removed guild. |
| `ReadyIsNotEarly` | `on_ready` comes only after every shard's latest READY was worked through. |
| `OneReadyTask` | A shard never has two ready tasks that both go on. |
| `NotReadyWhenClosed` | A closed client isn't ready and doesn't become ready. |
| `NoEventAfterClose` | A closed client announces no guilds. |
| `CacheMatchesDiscord` | The cache holds exactly the guilds that the bot is in. |
| `NoRequestFromOldSession` | A new session doesn't keep member requests of the old one. |
| `NoRequestForRemovedGuild` | No member request stays open for a guild that the bot left. |
| `NoRequestWithoutSend` | No open request has a send that was given up. |
| `NoQueryLeft` | `query_members()` leaves nothing in `_chunk_requests`. |
| `NoOrphan` | Nobody waits for a future that nothing can resolve. |
| `CacheIsHonored` | `chunk(cache=True)` caches the members, also if it joins a request without caching. |
| `ClientBecomesReady` (liveness) | Once every shard had a READY, `wait_until_ready()` ends, unless the client is closed. |
| `SessionBecomesReady` (liveness) | Every READY leads to `on_ready` or `on_shard_ready`, unless a newer READY replaces it. |
| `GuildsAreAnnounced` (liveness) | Every GUILD_CREATE leads to an event, unless the guild goes away or a new session starts. |
| `CallsEnd` (liveness) | `chunk()` and `query_members()` end, unless the guild stays unavailable. |

Every run is finite, because READYs, guild changes, faults and callers are limited in number. So "forever" means: nothing
is left that has to happen. The `Rest...` invariants say the four liveness properties in that way, which TLC checks much
faster. `Liveness.cfg` and `LivenessShards.cfg` check the real temporal formulas on smaller cases.

Liveness needs assumptions about what surely happens. The model assumes that tasks run, timers fire, and a send returns or
raises. It assumes that Discord answers a request it received while the connection and the guild are up, and that a dead
connection is noticed and then resumed or replaced. It assumes nothing about when faults, `close()` or user calls happen.

## Bugs

"Severity" is about a bot in production. Lines refer to commit 6a4a72e4. Each bug has a config with its own name, which
fixes all other bugs and fails with the property given here (for a liveness property, with its `Rest...` form). The test is in `repro/test_ready_chunking.py`.

| Bug | What happens | Where in `discord/` | Trigger | Property | Severity | Test |
| --- | --- | --- | --- | --- | --- | --- |
| `NoAnswer` | `chunk()` waits forever, and so does every later `chunk()` for that guild. At startup, the guild never gets its members. | `state.py:679`, `1277-1287`, `1987` | The request is lost with a connection that is then resumed; or Discord refuses it with RATE_LIMITED, for example because the bot restarted within 30 s; or an outage swallows it. | `CallsEnd` | high | `test_no_answer*` |
| `GatherCancel` | The other shards' ready tasks are cancelled. They never dispatch `on_shard_ready`, and their guild events go into a queue that nobody reads. | `state.py:1890`, `1947` | One shard gets a second READY before `on_ready`. | `SessionBecomesReady` | high | `test_gather_cancel` |
| `SendKillsReady` | The ready task dies. `on_ready` never comes, and no guild event ever again. | `state.py:618`, `1912` | A member request fails to send, and the session is then resumed. | `ClientBecomesReady` | high | `test_send_kills_ready` |
| `LateGuild` | The guild is dropped: no event, no members. | `state.py:613-641`, `1907-1935` | A guild arrives while the ready task waits for members. Since Python 3.12 also in the instant when the 2 s run out. | `GuildsAreAnnounced` | high | `test_late_guild*` |
| `ShardClear` | Callers of `chunk()` wait forever, and the new session never asks for the members. | `state.py:1951-1953` | A shard gets a new session after `on_ready`, while a request is open. | `NoRequestFromOldSession` | high | `test_shard_clear*` |
| `WrongEvent` | `on_guild_join` for a guild that went down, `on_guild_available` for one the bot just joined or was removed from, or for one of the old session. | `state.py:621-637`, `1301`, `1915-1931`, `1955` | A guild changes while its members load, or the bot joins one before `on_ready`. | `GuildEventsAreTrue` | medium | `test_wrong_event*`, `test_old_queue` |
| `OwnedSend` | Everybody who joined the request waits forever, and so do later callers. It was never sent. | `state.py:1279-1283` | The first caller's send fails, or that caller is cancelled while the send limit holds it back. | `CallsEnd` | medium | `test_owned_send*` |
| `LostWakeup` | `chunk()` waits forever and `query_members()` for 30 s, for an answer that already came. | `state.py:145-161`, `598-601`, `1283-1287` | The request ends before its send returns: by a READY during the send limit, or because the answer is faster than a full send buffer. | `CallsEnd` | medium | `test_lost_wakeup*` |
| `Evicted` | `chunk()` waits forever. | `state.py:1345-1365`, `1431` | The bot is removed from the guild meanwhile. | `CallsEnd` | medium | `test_evicted` |
| `SwallowedCancel` | The old ready task goes on next to the new one. `on_ready` comes early and twice. | `state.py:613`, `630`, `1907`, `1924` | Python 3.8 to 3.11 only: a second READY while guilds or members arrive. | `ReadyIsNotEarly` | medium (none on 3.12+) | `test_swallowed_cancel` |
| `TaskRef` | `on_ready` comes early and twice. | `state.py:652` | Three READYs before `on_ready`. | `ReadyIsNotEarly` | low | `test_task_ref*` |
| `SendKillsEvent` | `on_guild_join` or `on_guild_available` is lost. | `state.py:1296` | The member request of a new guild fails to send. | `GuildsAreAnnounced` | medium | `test_send_kills_event` |
| `Phantom` | `client.guilds` keeps guilds that the bot isn't in. | `state.py:1972` | With shards: the bot is removed while the shard is offline, and a new READY follows. | `CacheMatchesDiscord` | medium | `test_phantom` |
| `Closing` | The client becomes ready after `close()`, also after `clear()` and a new login that had no READY. `AutoShardedClient.is_ready()` stays true after `close()`. `chunk()` waits forever, and guild events come after the end. | `client.py:804-815`, `shard.py:551-560` | `close()` while the ready task, a guild task or a caller waits. | `NotReadyWhenClosed` | medium | `test_closing*` |
| `QueryLeak` | The request stays in `_chunk_requests` until the next READY. | `state.py:593-604` | `query_members()` times out, fails or is cancelled. | `NoQueryLeft` | low | `test_query_leak` |
| `CacheIgnored` | The members aren't cached. | `state.py:1277-1282` | `chunk(cache=True)` joins a request of `chunk(cache=False)`, with the joined-member cache off. | `CacheIsHonored` | low | `test_cache_ignored` |

`ClosingReopened.cfg` shows the second half of `Closing`: `clear()` and a new login.

## Fixes

`repro/proposed_fixes.patch` applies to commit 6a4a72e4. The model describes these fixes:

| Bug | Smallest fix |
| --- | --- |
| `NoAnswer` | Send the request again when Discord gives a reason to. RATE_LIMITED: after its `retry_after`. RESUMED, or the end of a guild's outage: 30 s after the last send, which is Discord's limit for such requests. An answer that comes before that still counts. There is no other timer. |
| `GatherCancel` | `asyncio.wait` instead of `asyncio.gather`. It doesn't cancel the tasks it waits for. |
| `SendKillsReady`, `SendKillsEvent` | Log the error and go on. |
| `LateGuild` | When the 2 s run out, take a guild that is in the queue anyway. If there is none, delete the queue right there, so that later guilds are handled as usual. |
| `ShardClear` | Always end the shard's old requests on READY. |
| `WrongEvent` | Remember for each guild whether the bot joined it. Check the cache before the event. Start each READY with a new queue. |
| `OwnedSend` | The send runs in a task of the request, not of the first caller. If it fails, every caller gets the error. |
| `LostWakeup` | A request remembers that it has ended. |
| `Evicted` | End the guild's requests when the bot is removed. |
| `SwallowedCancel` | `asyncio.wait` for the members. After a guild was taken from the queue, check that this task is still the current one. |
| `TaskRef` | A ready task clears `_ready_task` only if that is itself. |
| `Phantom` | On READY, remove the shard's guilds before adding the listed ones. |
| `Closing` | After the sockets are closed: cancel and forget the ready tasks, end all requests, clear `_ready`. `clear()` ends requests too. Announce no guilds while the client is closed. |
| `QueryLeak` | `finally: self._chunk_requests.pop(...)`. |
| `CacheIgnored` | Turn on caching for the shared request, and cache what already arrived. |

A guild counts as joined if GUILD_CREATE doesn't say `unavailable: false` and the guild isn't cached. READY lists every
guild the bot is in, so a guild from READY is never mistaken for a new one, whatever Discord puts in that field.

### What users would notice

- `chunk()` can raise the error of a failed send for every caller, not only the first. Before, the others waited forever.
- `chunk()` can take up to 30 s longer after a RESUMED, and `retry_after` longer after a RATE_LIMITED. Before, it never ended.
- `chunk()` returns what has arrived so far if the bot is removed from the guild or the client is closed.
- `on_guild_join` now also comes for a guild that is joined before `on_ready`. Before, that was `on_guild_available`.
- A guild that arrives while others load their members is announced at once, so possibly before `on_ready`.
- If a guild goes down or is left while its members load, `on_guild_available` doesn't come.
- With shards, `on_ready` comes even if loading members failed for one shard.
- With shards, a guild that a new READY doesn't list leaves the cache. As without shards, `on_guild_remove` doesn't come.
- `AutoShardedClient.is_ready()` is false after `close()`, like `Client.is_ready()`.

### Together with the gateway fixes

`specs/gateway-client/repro/proposed_fixes.patch` (commit 21d49e85) changes the same place in `Client._close`: it moves
`self._ready.clear()` into a `finally` block. That one hunk has to be merged by hand: `self._connection.stop()` goes right
before `if self._ready is not MISSING:`, inside the `finally`. All other hunks apply as they are. Both change
`AutoShardedClient` in `shard.py`, but in different places. The shard supervisor prototype (commit 38fa02e7) edits
`AutoShardedClient._close` close to the lines added here; the two were not tried together.

With both patches: the 416 existing tests, all tests in `repro/` and the gateway's `repro/run.py` show no bug, and the
reopened client in the gateway's `repro/limits.py` no longer becomes ready without a READY.

## Known limits

These remain with the fixes.

- **No signal, no retry.** If Discord drops a request on a healthy connection, for a guild that is up, without
  RATE_LIMITED, nothing tells the library. `chunk()` then waits until the session, the guild or the client changes. Nobody has
  observed this. A caller can use `asyncio.wait_for`.
- **An unavailable guild.** `chunk()` for a guild in an outage may wait until the guild is back.
- **A connection that is down.** A request that is due while no connection is open fails with the connection's error.
- **Slow answers.** If an answer takes longer than 30 s and the session is resumed meanwhile, the request starts over.
- **`query_members()`** isn't sent again. It keeps its 30 s timeout.

## Looked like bugs, but aren't

- A READY ends `chunk()` with the members that arrived so far, maybe none. That is a deliberate change (issue 9571).
- `is_ready()` stays true during a later READY, while the cache fills again. It means that the client was ready once since
  it was opened. After the first `on_ready`, a single shard's new session leads to `on_shard_ready` only.
- `wait_until_ready()` keeps waiting after `close()`. `Client.clear()` can open the client again.
- `on_ready` can come more than once. The documentation says so.
- Chunks that arrive after the ready task's own timeout (5 s or more) still count. The request stays open.

## Results

With all fixes, TLC finds no error and every search is complete. "Change" means that a guild goes down, is left or is
joined. "Guild task" means a `_chunk_and_dispatch`. TLC ran with 2 workers.

| Config | Limits | States generated | Distinct | Time |
| --- | --- | --- | --- | --- |
| `ReadyChunking` | 2 callers, 2 READYs, 1 guild task, 1 change, close | 2,873,396 | 354,097 | 43 s |
| `Faults` | 2 callers, 1 READY, 1 change, 2 faults | 332,224 | 50,439 | 7 s |
| `Queries` | 1 caller, 1 query, 2 READYs, 1 change, 1 fault | 1,579,418 | 197,343 | 26 s |
| `Restarts` | 3 READYs, 1 guild task, 2 changes | 527,601 | 100,810 | 13 s |
| `Reopened` | 1 caller, 2 READYs, 1 guild task, 1 change, close and reopen | 879,868 | 144,175 | 18 s |
| `OldPython` | as `Reopened`, on Python 3.8 to 3.11 | 879,868 | 144,175 | 16 s |
| `TwoGuilds` | 2 guilds, 2 READYs, 1 guild task, 1 change | 957,581 | 205,977 | 27 s |
| `Larger` | 1 caller, 2 READYs, 2 guild tasks, 2 changes, 2 faults | 52,522,492 | 7,050,760 | 11 min 2 s |
| `OneShard` | sharded: 1 caller, 3 READYs, 1 guild task, close and reopen | 3,304,991 | 412,703 | 48 s |
| `TwoShards` | 2 shards with 1 guild each, 3 READYs, close | 166,862 | 34,214 | 8 s |
| `TwoShardsReopened` | 2 shards, 1 guild, 4 READYs, close and reopen | 589,594 | 121,825 | 16 s |
| `LargerShards` | 2 shards with 1 guild each, 3 READYs, 1 change, 1 fault | 8,826,633 | 1,419,351 | 3 min 14 s |
| `Liveness` | temporal formulas: 1 caller, 1 READY, 1 guild task, 1 change, 1 fault | 58,347 | 11,611 | 9 s |
| `LivenessShards` | temporal formulas: 2 shards, 1 guild, 2 READYs, 1 fault | 7,851 | 2,185 | 4 s |

With one bug left in, TLC finds the bug in a few seconds:

| Config | Violated property | Steps to the bug |
| --- | --- | --- |
| `NoAnswer` | `RestCallsEnd` | 8 |
| `GatherCancel` | `RestSessionReady` | 10 |
| `SendKillsReady` | `RestClientReady` | 8 |
| `LateGuild` | `RestAnnounced` | 5 |
| `ShardClear` | `NoRequestFromOldSession` | 8 |
| `WrongEvent` | `GuildEventsAreTrue` | 4 |
| `OwnedSend` | `RestCallsEnd` | 8 |
| `LostWakeup` | `RestCallsEnd` | 7 |
| `Evicted` | `RestCallsEnd` | 8 |
| `SwallowedCancel` | `ReadyIsNotEarly` | 7 |
| `TaskRef` | `ReadyIsNotEarly` | 8 |
| `SendKillsEvent` | `RestAnnounced` | 9 |
| `Phantom` | `CacheMatchesDiscord` | 2 |
| `Closing` | `NotReadyWhenClosed` | 5 |
| `ClosingReopened` | `ReadyIsNotEarly` | 6 |
| `QueryLeak` | `NoQueryLeft` | 4 |
| `CacheIgnored` | `CacheIsHonored` | 3 |

The current code, with no fix, fails too: `AsWritten` with `NoRequestForRemovedGuild`, `AsWrittenShards` with
`CacheMatchesDiscord`. These are the first violations that TLC meets, not the only ones.

Every property fails in some config. For the properties that no bug config shows, there are nine `Fails_...` configs, each
named after its property and run on the current code. All four temporal formulas are among them.

Every action happens in some config. `EvSendRaises`, `RtSendRaises` and `AggFails` happen only without the fixes, which
make them impossible. The two `CoverageAsWritten...` configs show them.

## How to run

From this directory, with `tla2tools.jar`:

```
java -XX:+UseParallelGC -cp tla2tools.jar tlc2.TLC -lncheck final -coverage 1 -config ReadyChunking.cfg ReadyChunking.tla
```

The Python side, from the root of the repository:

```
python -m pytest specs/ready-chunking/repro                       # current library: every bug test is an expected failure
git apply specs/ready-chunking/repro/proposed_fixes.patch
python -m pytest specs/ready-chunking/repro --runxfail            # patched library: everything passes
```

`repro/world.py` runs the real client, state, `DiscordWebSocket` and send limit. Only the socket and the clock are fake.
`repro/test_proposed_fixes.py` tries to break the fixes: cancellation, errors and `close()` at every step, and event
handlers that call `chunk()`, `query_members()`, `close()` or leave the guild. It is skipped without the patch.
`test_swallowed_cancel` needs Python 3.11 or older.

## Assumptions that TLC doesn't check

- Discord replays missed events before RESUMED, and allows one request for all members per guild every 30 s, else it sends
  RATE_LIMITED. That is what its documentation says. No real server was contacted.
- Nobody has observed whether an outage swallows a request. The fix only sends it again if no answer came.
- An answer's chunks arrive in order on one connection. So a lost chunk means that the rest of the answer is lost too.
- The numbers of guilds, callers, READYs and faults are small. Requests of different guilds don't affect each other, one
  guild per shard is enough for the shards, and two callers are enough for "the first one" and "somebody who joins".
  Three READYs are needed for `TaskRef`; a fourth is used after reopening.

## Left out

- The contents of guilds and members, and members that join or leave while a guild loads.
- The length of timers. A timeout can fire at any time, so the model allows more orders than the real clock does.
- The send limit itself and the order of sends. A send takes any time, then succeeds or raises.
- A request sent on the new connection before its RESUMED. The patch doesn't send it again; a test covers it.
- The socket, the reconnect loop and the shard supervisor. Other models cover them.
- Two calls of `clear()`, and `clear()` while `close()` still runs.
