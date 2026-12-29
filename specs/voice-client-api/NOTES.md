# VoiceClientApi: work in progress

Delete this file once `README.md` exists. The model isn't finished, and no result for it is final.

## State

- `repro/fake_discord.py`: a fake Discord under the real library. Only the gateway socket and the voice websocket are fake.
- `repro/repro.py`: one or more tests per bug. Each asserts the right behavior, so it fails on today's code. pytest doesn't collect it by itself, because the file isn't called `test_*`.
- `VoiceClientApi.tla`: the model, with all 20 bugs behind `Fixed`.
- `t21.cfg`, `t30.cfg`, `l11.cfg`, `l20.cfg`: exploration configs with every bug fixed. `t` checks safety and `l` liveness. The digits are `MaxOps` and `MaxFaults`. They aren't deliverables.

## Bugs, all in the code at 6a4a72e4

"Reproduced" means the test failed against the real library, on Python 3.14 unless it says otherwise.

| Name | Bug | Where | Reproduced | Fix as modeled |
| --- | --- | --- | --- | --- |
| `cancel` | Cancelling `connect()` leaves its client registered, its thread running and the bot in the channel. The next `connect()` says "Already connected". | voice_state.py `connect`, `_wrap_connect`; abc.py `connect` | yes, 3 ways | wait for the connector with `asyncio.wait`; if the caller is cancelled, `disconnect(wait=True)`, then raise |
| `restart` | A move during a join makes `connect()` raise CancelledError, though nobody cancelled it, and the client goes on. `test_a_move_while_joining_starts_over` expects this today. | `soft_disconnect`, `connect` | yes | keep waiting for the connector that took over |
| `joining` | `disconnect()` doesn't stop the first join. It joins again after its 1 to 7 s sleep. | `disconnect` | yes, 2 ways | cancel the connector too, unless the client is closing already |
| `handler` | An event handler that was closing the websocket joins again after `disconnect()`. | `voice_state_update`, `voice_server_update` | yes | don't restart a client that has been disconnected |
| `force` | `disconnect()` without `force` on a client that is reconnecting only unregisters it. It joins again by itself. | `disconnect`, voice_client.py `disconnect` | yes | drop the early return |
| `evict` | An ended client's `disconnect()` or `cleanup()` unregisters its replacement, or takes it out of voice. | voice_client.py `cleanup`; `_voice_disconnect` | yes, 3 ways | only remove itself; send no leave if another client is registered |
| `stale` | After a failed `connect()`, an immediate retry takes the old client's leave for a kick, and fails. | `voice_state_update`, `_wrap_connect` | yes, 2 ways | ignore a leave before the client has heard of its own join; a failed join waits for its leave, except after a timeout |
| `owed` | `disconnect()` during a reconnect stops waiting at the reconnect's leave. | `_voice_disconnect`, `disconnect` | yes | count the leaves owed. **Not right yet, see below.** |
| `swallow` | A `disconnect()` that is cancelled while it waits returns normally. | `disconnect` | yes | clean up, then raise |
| `oldpython` | On Python 3.8 to 3.10 `asyncio.TimeoutError` isn't `TimeoutError`, so a leave that isn't confirmed leaves the client registered. | voice_state.py:617 | yes, on 3.10.8 | catch `asyncio.TimeoutError` |
| `silent` | `move_to()` returns normally when it times out. Its docs say it raises. | `move_to` | yes | raise |
| `movestate` | `move_to()` sets the state to `set_guild_voice_state`. A cancelled move leaves it there, so a healthy client says it isn't connected. If Discord leaves the old websocket open, the client is stuck. | `move_to`, `_move_to` | yes, 2 ways | don't touch the state: treat it like a moderator's move |
| `arrive` | `move_to()` returns once the client is connected, even in the old channel. | `move_to` | yes | also wait for the channel |
| `pending` | `move_to()` back to the current channel does nothing while a move away from it is under way. | `move_to` | yes | remember the channel last asked for |
| `gone` | `move_to()` keeps waiting for a client that was disconnected, forever without a timeout. Called on such a client, it puts the bot in voice with no client. | `move_to` | yes, 2 ways | raise ClientException |
| `clock` | Every change of state restarts `move_to()`'s timeout. | `_wait_for_state` | yes, with state changes made by hand | one timeout for the whole wait |
| `channel` | A second move that arrives in `got_voice_server_update` doesn't update the channel, so the client moves the bot back. | `voice_state_update` | yes | always update the channel |
| `late` | The state is set after the old websocket has closed. With two server updates, that can overwrite `connected` for good. | `voice_server_update` | yes | set it first |
| `early` | The state is set after the send returns, and events that arrive before that are misread. It needs a paused transport, so it's rare. | `_inner_connect`, `_voice_disconnect` | yes, for a join and a leave | set it first, and undo it if the send fails |
| `shutdown` | On Ctrl+C, `Client.close()` waits up to 30 s per guild for an event that nobody reads. | `disconnect` | yes, with a 1 s timeout | don't wait when the client is closing |

`fake_discord.py` changed after the last run of these tests: a join to the channel the bot is already in no longer gets a new voice server, and `test_early_join` and `test_early_leave` now wait for events instead of sleeping. Run all of them again.

## TLC results so far

Each is for the model as it was at that moment. The model has changed since, so none counts as a final result.

| Config | Result |
| --- | --- |
| `t30.cfg` | No error, 90,486 states, 33 s. It ran before the last two changes to the model. |
| `t21.cfg` | `NoStaleKick` violated. Open, see below. |
| `l11.cfg`, `l20.cfg` | Violated by two endless loops, which the last two changes are meant to rule out. The new runs hadn't started when work paused. |

The last two changes, both assumptions for the README:
- The 1 to 7 s sleep after a rejected handshake outlasts the events on their way, as in Ducky's `VoiceReconnect.tla`.
- Joining the channel the bot is already in brings a voice state update, but no new voice server. Discord's docs say a server update is sent when connecting at first and when the server fails over. If it did send one each time, a move during a join would make the library join again forever. This isn't checked against the real Discord.

Nothing has been run with fixes left out, so the model hasn't shown any of the bugs yet. Only the tests have.

## Open problem

In `t21.cfg`, a moderator kicks the bot while `move_to()` is being sent. Discord then has: kick, join, and the leave the client sends after a rejected handshake. The client takes the kick for the leave it's owed, and then its own leave for a kick, and gives up. Decide whether to:
- treat it as unavoidable, because the events don't say who caused a leave, and state it as an exception of `NoStaleKick`; or
- find a rule for `owed` that gets it right.

## Next steps

1. Settle the open problem, then run `t21`, `t30`, `l11` and `l20` until they pass.
2. Write `VoiceClientApi.cfg`, `AsWritten.cfg`, one config per bug, one with `Reconnect = FALSE`, and one with `Endless = {"refuse"}` for `clock`.
3. Run `-coverage 1`, and compare with `N = 3` and larger `MaxOps` and `MaxFaults`.
4. Run the repro tests again, on 3.14 and, for `oldpython`, on 3.10.
5. Write `README.md`. Remove this file and the exploration configs.

For the README's "left out": a leave that is never sent, because the gateway is down or the task was cancelled while rate limited, leaves the bot shown in voice. `connect()` called while `Client.close()` runs isn't modeled either.

The existing suite passed except for tests in `tests/test_voice_reconnect.py` that use short real timeouts. A different one failed each time, on an overloaded machine: `test_reconnecting_goes_on_until_it_works[failures0]`, then `[failures1]` and `test_a_kick_fails_the_join_at_once`.
