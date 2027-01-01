# The voice client API

A bot joins a voice channel with `channel.connect()`. That returns a `VoiceClient`, which has `move_to()` and
`disconnect()`. This folder checks what happens when a program uses those calls in unlucky ways: several tasks at once,
a call that is cancelled halfway, a move during a join, a new gateway session, or `Client.close()` in the middle of
anything.

Behind a `VoiceClient` is a `VoiceConnectionState` (`discord/voice_state.py`). It works like this:

- To join, move or leave, the library sends one message over the bot's main connection to Discord, the *gateway*.
- Discord answers a join or a move to another channel with two events. The *state* event says which channel the bot is
  in. The *server* event says which voice server to use, with a new token. Discord documents no order for the two. It
  answers a leave with a state event without a channel. When a moderator moves or kicks the bot, the same events come,
  and nothing in them says who did it.
- With both events, a task called the *connector* opens a websocket to the voice server and does a handshake. Then a
  second task, the *runner*, watches that websocket and reconnects when it closes.
- The library allows one voice client per guild. The one it has is the *registered* client, and gets the events.

This folder has a TLA+ model of that. It and the code show 26 bugs. All of them are fixed. TLA+ is a
language for describing a system as steps. The program TLC then tries every order in which the steps can happen.

## Bugs

"The original library" and the line numbers are those of commit 64186693, which has the DAVE fixes. Lines are in
`discord/voice_state.py` unless another file is named. Every fix comes with a section in `tests/test_voice_client.py` that
has the name of the bug. The section for `kept` and `persist` is "A new gateway session".

| Name | What goes wrong | Where | Trigger | Property broken | Config | Severity | Fixed |
|---|---|---|---|---|---|---|---|
| `cancel` | The client stays registered and the bot stays in the channel, though `connect()` raised. From then on, `connect()` says "Already connected to a voice channel." | 537-546, `abc.py:2152` | `connect()` is cancelled, for example by `asyncio.wait_for` around it | `NothingLeft` | `No_cancel` | high | yes |
| `gone` | `move_to()` waits for a client that no longer exists, forever if it has no timeout. Called on such a client, it brings the bot back into voice with no client. | 688-710 | the bot is kicked, or somebody disconnects it, before or during `move_to()` | `CallsEnd`, `StaysEnded` | `No_gone`, `No_gone_Zombie` | high | yes |
| `joining` | `disconnect()` doesn't stop a first join. The bot joins again up to 7 s later. | 609 | `disconnect(force=True)` while `connect()` still runs | `StaysEnded` | `No_joining` | high | yes |
| `force` | `disconnect()` without `force=True` unregisters the client and does nothing else: the bot stays in voice, and the client keeps running. | 605, `voice_client.py:462` | `disconnect()` while the client connects or reconnects | `FullDisconnect`, `Vanishes` | `No_force`, `No_force_Vanishes` | high | yes |
| `evict` | An old client unregisters its replacement and takes it out of voice. | `voice_client.py:193`, 754-763 | `disconnect()` twice, or on an old client, while a new one exists | `NoEviction` | `No_evict` | medium | yes |
| `stale` | A new client takes the answer to an earlier client's leave for a kick, and gives up. So the join after a failed one fails too. | 411-420 | `connect()` right after one that timed out or was rejected | `NoStaleKick` | `No_stale` | medium | yes |
| `restart` | `connect()` raises `CancelledError`, though nobody cancelled it, and its client goes on. | 524, 537, 667 | the bot is moved while it joins | `NoFalseCancel` | `No_restart` | medium | yes |
| `shutdown` | `Client.close()` waits up to 30 s for each voice client, for an event that nobody reads. | 647-653 | Ctrl+C while the bot is in voice | `QuickExit` | `No_shutdown` | medium | yes |
| `rejoin` | A bot that is moved while it joins sends another join. If a second move is on its way, that join undoes it, which looks like yet another move. The bot then jumps between the two channels without end: 33 extra joins in a second, with 20 ms between bot and Discord. | 454, 510, 563 | two quick moves while the bot joins | `KeepsMoves`, `Settles` | `No_rejoin`, `No_rejoin_Endless` | medium | yes |
| `silent` | `move_to()` returns as if it had worked when it times out. Its documentation says it raises. | 706-710 | Discord ignores the move, for example because the channel is full | `HonestMove` | `No_silent` | medium | yes |
| `movestate` | A healthy client says it isn't connected, or never follows a move. `move_to()` overwrites the state that says it's connected. | 898-900 | `move_to()` is cancelled or ignored, or Discord leaves the old websocket open after a move | `Settles` | `No_movestate` | medium | yes |
| `handler` | An event handler that was closing a websocket restarts the connection afterwards, though the client was disconnected or has already followed a second move. | 453-461, 509-518 | `disconnect()`, or a second move, in the moment after a move during a join | `StaysEnded` | `No_handler` | low | yes |
| `arrive` | `move_to()` returns while the bot is still in the old channel. | 705 | two `move_to()` calls at once, or a move while reconnecting | `HonestMove` | `No_arrive` | low | yes |
| `pending` | `move_to()` back to the current channel does nothing while a move away from it is under way. The bot ends up in the other channel. | 694 | two `move_to()` calls at once | `HonestMove` | `No_pending` | low | yes |
| `swallow` | A cancelled `disconnect()` returns normally, so the task that was cancelled goes on. | 656 | `disconnect()` is cancelled while it waits for Discord's answer | `CancelArrives` | `No_swallow` | low | yes |
| `oldpython` | On Python 3.10, `asyncio.TimeoutError` isn't `TimeoutError`, so `disconnect()` raises it and leaves the client registered. | 654 | Python 3.10, and Discord doesn't confirm a leave in time | `NothingLeft` | `No_oldpython` | low | yes |
| `clock` | Every change of state starts `move_to()`'s timeout again, so it can wait far longer than asked. | 746 | the client fails to reconnect again and again during a move | `CallsEnd` | `No_clock` | low | yes |
| `channel` | The client overlooks a move, joins its old channel again, and so takes the bot back there. | 447 | a move while the bot joins, whose event arrives after the client was rejected and has left to try again | not modeled | none | low | yes |
| `late` | The client says for good that it isn't connected, though it is. The state is written after a wait, over a newer one. | 499-500 | two moves while the old websocket closes slowly | `Settles` | `No_late` | low | yes |
| `early` | The client misreads Discord's answer, because it writes down what it asked for only after the send has returned. The join then times out. | 563-566, 761-763 | the answer comes before the send returns, which needs a full network buffer | `NoMissedAnswer` | `No_early` | low | yes |
| `uncached` | The client loses its channel. `disconnect()` raises `AttributeError`, and the client stays registered, so nobody can connect again. `VoiceProtocol.cleanup()` raises too when the channel is `None`. | 903, `voice_client.py:192` | the bot is moved to a channel that isn't in the cache, for example because the guild came from `fetch_guild` | not modeled | none | medium | yes |
| `endpoint` | The client drops the server event it waits for as a repeated one, and uses an old token. The voice server rejects that, so the client leaves and joins again, or gives up with `reconnect=False`. | 470-479, 504-505 | the bot joins or moves, and Discord sends a server event without an endpoint first, then one with the same token and the endpoint from before | not modeled | none | low | yes |
| `codes` | The client goes on joining after Discord has told it not to: without end while it reconnects, and up to five times in `connect()`. On an open connection it obeys the same codes. | 578-588, 868 | the voice server refuses a handshake with close code 4014, 4021 or 4022 | `HeedsRefusal` | `No_codes` | medium | yes |
| `seqack` | The heartbeats of a new voice session acknowledge a message of the old one. | 767-768 | the bot moves or reconnects after it got a numbered message | not modeled | none | low | yes |
| `kept` | The library forgets its voice clients when the gateway starts a new session. The bot stays out of voice, and nothing ends the old client. | `state.py:360`, 787 | Discord ends the gateway session of a bot in voice | `Vanishes` | `No_kept` | high | yes |
| `persist` | A client that was moved gives up when its next connection fails, though `reconnect=True`. A client that wasn't moved goes on trying. | 686-696 | the voice server or the gateway can't be reached just after a move | `EndsForAReason` | `No_persist` | medium | yes |

`codes` and `seqack` were found by comparing the library with Discord's documentation, `codes` in its
[voice close codes](https://docs.discord.com/developers/topics/opcodes-and-status-codes.md) and `seqack` in its
[heartbeats](https://docs.discord.com/developers/topics/voice-connections.md). Sequence numbers aren't in the model,
because nothing that it describes depends on them.

`oldpython` was reproduced on Python 3.10.8 and can't happen on newer versions. All others were reproduced on 3.14.6.
`clock` was reproduced by changing the state by hand, `early`, `late` and `handler` by holding up a send or a close, and
`restart`, `rejoin`, `channel` and part of `joining` and `stale` by holding up a handshake or its websocket. The rest need
no more than an ordinary delay.

The DAVE stack fixes the other half of `channel`: a move whose server event comes before its state event.

## Fixes

The fixes rest on eight rules. Each covers several bugs.

1. **A client is closed once, and stays closed.** `disconnect()` marks the client before it waits for anything, and stops
   the connector as well as the runner. Afterwards nothing may join again. An event handler that was closing a websocket
   goes on only if nobody has closed or restarted the client meanwhile. A second `disconnect()` only waits for the first.
   (`joining`, `handler`, `force`, `gone`, part of `evict`)
2. **What the client asked for is written down before the send, and what it was told is written down at once.**
   `move_to()` leaves the state alone and follows its own move as it follows a moderator's. While no join is out,
   `move_to()` only changes the channel that the next join asks for. An event that arrives after that, but before the
   join, is from before the client left, so it changes nothing. (`early`, `late`, `channel`, `movestate`) **`move_to()`
   to the current channel sends nothing only if the client is connected there and none of its own requests can still
   take it away.** That is so if the last request was for this channel, or there was none. If a request failed or was
   cancelled, Discord may not have got it, so the next call sends one. Discord answers an extra request with a state
   event for the same channel. (`pending`) **It joins only if it isn't in voice.** A client that was moved while joining
   starts over with the events Discord sends for the move, and asks for nothing. (`rejoin`) **It counts the events to
   know which belong together** (`VoiceEvents`). Nothing in an event says so, but each move brings one of each kind, and
   each kind arrives in order. While there have been fewer server events than channels, the server of the current
   channel is still to come. `move_to()` returns only when it has come and the client is connected to it. A client that
   is moved while joining starts over with that server if it has it, and waits for it otherwise. A voice server change
   brings a server event alone. `move_to()` notes how many of those there have been. The count goes on when the client
   leaves, because the server event of the next join can arrive before the state event of the leave. All events from
   before the leave have come by then. So servers beyond the number of channels were voice server changes, or one of
   them belongs to the next join. Those that came before the client asked for that join can't belong to it, which is why
   the client remembers that number for each leave that Discord hasn't confirmed, until it does or a join times out.
   What that leaves open, the number noted by `move_to()` decides. So voice server changes from before a leave don't
   count any more, with one exception: the server event of an earlier move arrives between the join request and the
   confirmation of the leave, and `move_to()` hadn't noted the change. Then the count is one too high for each such
   change, until the next leave. A server that is still missing at a leave isn't waited for. The count starts anew
   with a client's first join: what came before was for an earlier client.
3. **A client only acts for its own place.** It unregisters only itself, whatever its channel is, and ignores a leave that
   arrives before Discord has confirmed its join. If its channel isn't cached, it keeps a copy of the old channel with the
   new ID. (`evict`, `stale`, `uncached`)
4. **`connect()` waits for the client, not for one task.** A move may replace the connector. If the caller is cancelled,
   `connect()` disconnects, then raises. (`cancel`, `restart`)
5. **One way to wait, with one timer.** It passes cancellations on. It never waits for events once the bot is shutting
   down. (`clock`, `swallow`, `oldpython`, `silent`, `arrive`, `shutdown`)
6. **`asyncio.timeout` instead of `asyncio.wait_for`**, or `async_timeout` on Python 3.10, which the library already
   needs there. Before Python 3.12, `wait_for` can lose a cancellation, and it runs the join in a task of its own, which
   sent a join after the leave.
7. **A close code means the same in a handshake as on an open connection.** Discord's documentation says "Should not
   reconnect" for three. After 4021 (rate limited) the client gives up at once. After 4014 (disconnected) and 4022 (call
   terminated) it first waits for the events of a move, because Discord sends these codes for a move too. The wait ends
   with the timeout of the connection attempt, or after 30 s if there is none. All other codes are retried as before,
   among them 4004 (authentication failed) and 4017 (encryption required), for which the documentation doesn't say
   whether to reconnect, and 1000, which it doesn't list. (`codes`) `_is_final` decides, in one place, for `connect()`,
   a reconnect and a move to a new voice server.
8. **A new gateway session starts every client over** (`session_lost`, `new_session`). READY keeps the clients. Nothing that
   the old session still owed a client can come any more, so it forgets what it asked for and what it was told, and counts
   the events anew. It joins once Discord has sent the guild, and ends if the channel is gone. It never asks to leave before
   that, because Discord ignores a leave by a session that didn't join. (`kept`) It goes to the channel of the latest
   `move_to()` that still waits, or else to the last one it heard of. A waiting `connect()`, `move_to()` or `disconnect()`
   goes on in the new session. While the gateway is away, only a `connect()` runs out of time: there can be no news for the
   others. **A connection that fails ends the client only if a `connect()` waits for it, if Discord has refused the client
   for good, or with `reconnect=False`.** (`persist`)

`seqack` needs no rule: a new session starts without a sequence number, and only a resumed one keeps it. The library
never resumes a voice session by itself.

Eight parts of the fixes have configs of their own, though the original library doesn't have these bugs. Other fixes
would bring them in. `halves` is the count of the events. Without it, `move_to()` returns before the client has the new
server, because `movestate` leaves the client connected during a move. A move during a join whose server event comes
first would wait for another one, because `rejoin` doesn't ask again. `older` is the rule for events from before a
leave. `wiped` is the count across a leave. If the count starts again at each leave, a server event that passed the
leave is lost, and every later `move_to()` raises `TimeoutError`.

The other five belong to `kept`. `anew` forgets what the old session owed. `deaf` ignores the state events of an old
session, because Discord can still have the bot in voice there, and move it or end that. A state event has the ID of the
gateway session that joined ([measured](../discord-behaviour.md#session-id-token-and-endpoint)). `outlast` is the wait
without a timeout while the gateway is away. `target` is the channel of a waiting `move_to()`. `guild` holds the join back
until the guild has come.

### What users notice

"Before" means the original library.

- `move_to()` raises `asyncio.TimeoutError` when the move doesn't happen in time, as its documentation says, and
  `ClientException` when the client is or gets disconnected. Before, it returned normally.
- During a move, the client stays connected until Discord has moved it: `is_connected()` stays true and audio goes on.
  When `move_to()` returns, the client is connected to the new voice server, as before.
- `disconnect()` without `force=True` also stops a client that is connecting or reconnecting. Before, it returned at once
  then. Now it leaves and waits for Discord's answer. If none comes, it waits for the timeout of `connect()`, or 30 s
  after `connect(timeout=None)`, where `disconnect(force=True)` waited forever before. `force` has no effect any more.
- A second `disconnect()` waits for the first one to finish, and sends nothing.
- A cancelled `disconnect()` cleans up at once and raises `CancelledError`.
- A cancelled `connect()` disconnects the bot, and doesn't wait for Discord's answer. It calls a subclass's `stop()` and
  `cleanup()`, but not its `disconnect()`.
- A move during `connect()` no longer raises `CancelledError`. `connect()` returns, connected to the new channel.
  Each such move starts the timeout of `connect()` again.
- After a move during `connect()`, the client doesn't join a second time, so it doesn't send its mute and deaf settings
  again either.
- A kick during `connect()` raises `ClientException` at once. Before, `connect()` went on until it raised
  `ConnectionClosed` (4014) or `TimeoutError`.
- `move_to(channel, timeout=None)` no longer returns if the bot ends up in another channel. It waits until the bot is
  in `channel` or the client is disconnected. "Known limits" has a case in which it goes on waiting there.
- `move_to()` to the current channel waits if the client isn't connected at that moment, or hasn't followed a move there
  yet. It may send a request then. As with every `move_to()`, that turns self-mute and self-deafen off.
- After a move to a channel that isn't cached, `channel` is a copy of the old one with the new ID. Its name and other
  attributes are still those of the old channel. Before, it was `None`.
- An ended client can't be used again. Calling its `connect()` raises `ClientException`.
- `disconnect()` and `cleanup()` of an old client leave its replacement alone.
- When Discord refuses to connect the bot with 4014, 4021 or 4022, `connect()` raises `ConnectionClosed` without another
  attempt, and a client that was reconnecting disconnects. It's unregistered, and a `move_to()` that waits raises
  `ClientException`. After 4014 and 4022, that takes up to the timeout of `connect()`, or 30 s after
  `connect(timeout=None)`. The 30 s are also for an open connection closed with these codes, where the client waited
  forever before.
- `Client.close()` still tells Discord that the bot leaves, but doesn't wait for the answer.
- The private `VoiceConnectionState._move_to` is gone.
- After a new gateway session, the bot joins its channel again, as muted or deafened as it was. `guild.voice_client` stays
  set. With `reconnect=False`, the client disconnects.
- `connect()` goes on in a new session. Its timeout counts from the start. With `reconnect=False`, it raises
  `ClientException` once the new session is there.
- A `move_to()` between READY and the guild sends nothing. It changes the channel of the next join, and returns when the
  client is connected there. While there is no gateway connection, it raises `ConnectionResetError`, as before.
- `disconnect()` sends nothing and waits for no answer if the client hasn't joined in the new session yet.
- A client that joins in a new session, or again after a lost connection, waits while the library may send nothing more on
  this gateway connection (110 requests per minute). Before, the join waited behind the limit and could time out there. Each
  new attempt then sent a leave and a join more. Requests to leave still wait behind the limit, and so do `disconnect()` and
  `Client.close()` while a client reconnects. In a new session they send nothing, and return at once.
- With `reconnect=True`, a client that was moved goes on trying if its connection fails. Before, it disconnected.

In a join, a move and a `disconnect()`, a subclass of `VoiceClient` sees its methods called with the same arguments and
in the same order as before (`test_a_subclass_sees_every_call`). Other `VoiceProtocol`s only get the changed `cleanup()`.

### Known limits

- **Events don't say who caused a leave.** If a kick passes a request on its way, a client can take the kick for the
  answer to its own leave, and then that answer for a kick. It gives up, as after a kick. `NoStaleKick` and
  `NoMissedAnswer` leave out runs in which a request and an event passed each other.
- **A move just before a reconnect can end the client.** Its voice websocket has closed, a moderator or `move_to()` moves
  the bot, and then the client leaves and joins again. If events of the move arrive after the client has asked to join,
  it takes them for the answer. The voice server rejects it, it leaves again, and the answers to its two leaves look like
  one answer and a kick. The events of the move, the leave and the join can arrive in 20 orders, counting how many of
  them come before the join. With the fixes, the client is lost in 10 of the 20 and works in the others. In the original
  library, all 20 go wrong: the client is lost in 9 of the same 10, and in the other 11 `move_to()` returns too early from
  then on. So in one order the fixes lose a client that stayed connected before: the state event of the move arrives
  before the join, and its server event after it, followed by the server event of the join, the leave, and the state event
  of the join. There, a server event passes a leave, which didn't happen in any of 24 measurements (see "Assumptions TLC
  doesn't check"). While a leave is unconfirmed, a state event is from before that leave. Ignoring it as an answer would
  save 6 of the 10 orders. But Discord never confirms a leave if it ignored the join before it, for example because the
  channel was full, and then the client would ignore the answer to its next join too: it would be back after 67 s instead
  of 32 s.
- **Discord doesn't say that it ignores a request.** Take a client in A that asks for B, and before Discord's answer
  arrives, asks to go back to A. If Discord ignores the second request, for example because A is full by then,
  `move_to(A)` returns, and then the client is moved to B. A further `move_to(A)` in that moment returns too.
  `HonestMove` leaves out this one case. Without the exception it fails.
- **`move_to()` to the current channel can return before an earlier move happens.** Take the same two calls, and Discord
  ignores nothing. `move_to(A)` returns at once, because the client is connected in A. It then follows the first move to B
  and the second one back to A. `move_to(B)` raises `TimeoutError` if the client never got connected in B.
- **A voice server change looks like the first half of a move.** Both are a server event alone. If one comes at the same
  time as a move, `move_to()` can return too early, before the client has the server of the new channel. After a request
  that failed or that Discord ignored, the library doesn't know which server events belong to it, so the next `move_to()`
  can return too early however long ago the change was. `HonestMove` leaves out early returns in these cases: the voice
  server changed while a move or a call was under way, or `move_to()` was called after a change while other events were on
  their way, while the client was still connecting to the new server, or after a request that had failed or was
  unanswered. The server event of an earlier client looks like a voice server change too, if it arrives after the next
  client has asked to join. The exception ends when the client moves to another channel with nothing under way, or when it
  leaves. It outlasts the leave if the server event of an earlier move arrives between the request to join again and the
  confirmation of the leave, and `move_to()` hadn't noted the change.
- **`move_to()` can raise `TimeoutError` though the client is there.** This is the same mistake the other way round. The
  server event of a move has arrived and the client is connected to the new server, but the state event is still on its
  way. A `move_to()` to that channel in this gap takes the server for a voice server change, and waits for another. It
  doesn't take a moderator: a move that the program asked for before the client was connected is enough. From then on, each
  `move_to()` to this channel raises `TimeoutError`, and with `timeout=None` it never returns, though audio works. A
  `move_to()` to another channel ends it (`test_a_wrong_timeout_ends_with_the_next_move`), and so does leaving, unless
  the server event of the next join passes the leave. Nothing in the events tells the two cases apart: after a voice
  server change, too, Discord's answer to a second request can arrive before the server event of the move.
  `NoFalseTimeout` leaves out exactly this case.
- **A call that ends just after a new session can leave the bot shown in voice.** Discord may have the bot in voice in the
  old session for a while, and ignores a leave by the new one. The bot is shown until Discord ends the old session.
- **The wait for the send limit takes no place in line.** A client looks every 0.5 s whether it may send, and everything
  that already waits goes first. At startup, the library asks for the members of each guild, if it's to cache them. A call
  then comes back after about as many minutes as the shard has guilds, divided by 110.
- **Leaving can undo a `move_to()`.** Take a client whose websocket has closed. It leaves and joins again while the answer to a
  `move_to()` is on its way, so it joins the old channel. `WhereWanted` leaves out this case.
- **Connecting again at once can fail.** If `disconnect()` comes while Discord hasn't answered a reconnect, or `connect()`
  is cancelled before Discord has answered it, the next client may get those answers. That attempt can fail or take
  longer. The one after it works (`test_connecting_while_a_reconnect_is_unanswered`).
- **A leave that is never sent leaves the bot shown in voice**, as before: when the gateway is down, or when the task is
  cancelled while the library's rate limiter holds the message back.
- `disconnect()` on a client that isn't in voice waits for its whole timeout, 30 s by default, for example while Discord
  ignores a reconnect. Before, only `disconnect(force=True)` did.
- Other `VoiceProtocol`s that are cancelled in `connect()` stay registered, as before.
- Before Python 3.12, `DiscordVoiceWebSocket.poll_event` in `gateway.py` can still lose a cancellation, because it uses
  `asyncio.wait_for`.
- `SocketReader`, the thread that reads voice packets, never ends if it's stopped while it still starts. That is
  `StartupReset` in the socket reader's model ([#69](https://github.com/zacker150/discord.py/pull/69)).

## Properties

| Property | In plain words |
|---|---|
| `NoEviction` | An ended client never unregisters its replacement or takes it out of voice. |
| `StaysEnded` | After `disconnect()`, a client never joins or moves again. |
| `FullDisconnect` | `disconnect()` disconnects, whatever the client is doing. |
| `NoStaleKick` | A client only gives up because of a kick if there was one. |
| `NothingLeft` | When `connect()` or `disconnect()` has returned or raised, no client is left that nobody will clean up. |
| `NoFalseCancel` | `connect()` raises `CancelledError` only if its task was cancelled. |
| `CancelArrives` | A cancelled task gets its `CancelledError`. |
| `HonestMove` | `move_to()` returns only if the client is connected in that channel, through the voice server it got for it, and no earlier `move_to()` leaves the bot elsewhere in the end. It raises otherwise. The exceptions are under "Known limits". |
| `NoFalseTimeout` | `move_to()` doesn't time out if the client is connected in that channel. The exception is under "Known limits". |
| `HeedsRefusal` | After Discord has refused a client with a code that forbids reconnecting, it only joins again if it was moved. |
| `KeepsMoves` | The library never moves the bot back to where it was before a move. |
| `KeepsRequest` | A join asks for the channel that `move_to()` chose since the client last left. |
| `NoMissedAnswer` | A join that Discord has answered doesn't time out. |
| `QuickExit` | `Client.close()` never waits out a timeout. |
| `WaitsForGuild` | After a new session, a client doesn't join before Discord has sent the guild. |
| `EndsForAReason` | With `reconnect=True`, a client only ends because of a call of the program, or because something in `Faults` ends it. Its configs have no kicks and no refusals. |
| `WhereWanted` | In the end, the bot is in the channel that the last `connect()` or `move_to()` asked for, or the client is gone. A `move_to()` that raised doesn't count. The exception is under "Known limits". |
| `CallsEnd` | Every call ends at some point. The exception is a `move_to()` without a timeout while its client lives. |
| `Settles` | In the end, the registered client is connected to the channel Discord has the bot in, or there is none. |
| `Vanishes` | In the end, a client that isn't registered is out of voice, with no task and no websocket. |

The last four are about what must happen at some point, the others about what may never happen. `TypeOK` only checks the
model itself. Every other property fails in at least one config below.

## Configs

| Config | What is fixed | Expected result | Different states | Time |
|---|---|---|---|---|
| `VoiceClientApi` | all fixed: 2 calls, 1 fault | passes | 371,426 | 37 min 38 s |
| `ThreeCalls` | all fixed: 3 calls, no faults | passes | 244,216 | 19 min 41 s |
| `TwoFaults` | all fixed: 1 call, 2 faults | passes | 43,132 | 2 min 6 s |
| `NoReconnect` | all fixed: `connect(reconnect=False)`, 2 calls, 1 fault | passes | 161,290 | 13 min 42 s |
| `NeverConnects` | all fixed: 2 calls, and errors that never stop. `Settles` is left out, since no client can connect then. | passes | 27,792 | 1 min 10 s |
| `Safety22` | all fixed: 2 calls, 2 faults, without `CallsEnd`, `Settles` and `Vanishes` | passes | 7,458,168 | 2 min 26 s |
| `Safety31` | all fixed: 3 calls, 1 fault, without those three | passes | 22,876,728 | 7 min 18 s |
| `Safety32` | all fixed: 3 calls, 2 faults, without those three, state event first | passes | 104,473,026 | 32 min 34 s |
| `Safety40` | all fixed: 4 calls, no faults, without those three | passes | 7,501,234 | 2 min 18 s |
| `Safety41` | all fixed: 4 calls, 1 fault, without those three, state event first | passes | 51,202,598 | 10 min 13 s |
| `Moves50` | all fixed: 5 calls that connect or move, no faults, without those three, state event first | passes | 6,088,553 | 2 min 2 s |
| `ThreeClients` | all fixed: 3 clients, 3 calls, 1 fault, without those three, state event first | passes | 10,123,740 | 3 min 41 s |
| `AnyOrder22` | all fixed: 2 calls, 2 faults, events of different moves mixed, without those three | passes | 9,499,862 | 3 min 12 s |
| `AnyOrder40` | all fixed: 4 calls that connect or move, no faults, events of different moves mixed, without those three | passes | 9,848,061 | 2 min 47 s |
| `Passing21` | all fixed: 2 calls, 1 fault, server events can pass leaves | passes | 717,166 | 1 h 12 min |
| `Passing22` | all fixed: 2 calls, 2 faults, server events can pass leaves, without those three | passes | 70,197,628 | 14 min 17 s |
| `Passing31` | all fixed: 3 calls, 1 fault, server events can pass leaves, without those three | passes | 510,952,812 | 2 h 57 min |
| `Session21` | all fixed: 2 calls, a new gateway session at any moment | passes | 181,514 | 17 min 19 s |
| `Session22` | all fixed: 2 calls, and 2 of these: a new session, a closed websocket, a mute, a slow send | passes | 1,642,902 | 1 h 48 min |
| `Session22All` | all fixed: 2 calls, 2 faults of any kind, new sessions among them, without those three | passes | 10,535,426 | 3 min 3 s |
| `SessionPassing` | all fixed: 2 calls, and 2 of these: a new session, a closed websocket, a move, a new voice server. Server events can pass leaves. Without those three | passes | 69,273,156 | 19 min 30 s |
| `SessionNoReconnect` | all fixed: `connect(reconnect=False)`, 2 calls, 2 faults of any kind, without those three | passes | 2,782,106 | 1 min 2 s |
| `Session31` | all fixed: 3 calls, a new session, without those three | passes | 9,365,286 | 2 min 26 s |
| `Session32` | all fixed: 3 calls, 2 faults as in `Session22`, without those three | passes | 96,159,716 | 33 min 59 s |
| `AsWritten` | nothing fixed: 2 calls, 1 fault | `NothingLeft` fails | 25 | 9 s |
| `No_anew` | all but `anew`: 2 calls, 2 faults | `NoFalseTimeout` fails | 447,241 | 18 s |
| `No_arrive` | all but `arrive` | `HonestMove` fails | 28,776 | 12 s |
| `No_cancel` | all but `cancel` | `NothingLeft` fails | 25 | 9 s |
| `No_clock` | all but `clock` | `CallsEnd` fails | 26,477 | 1 min 37 s |
| `No_codes` | all but `codes` | `HeedsRefusal` fails | 39,255 | 12 s |
| `No_deaf` | all but `deaf`: 1 call, 2 faults | `NoStaleKick` fails | 5,588 | 6 s |
| `No_early` | all but `early` | `NoMissedAnswer` fails | 2,393 | 9 s |
| `No_evict` | all but `evict` | `NoEviction` fails | 205 | 9 s |
| `No_force` | all but `force` | `FullDisconnect` fails | 27 | 12 s |
| `No_force_Vanishes` | all but `force` | `Vanishes` fails | 378,246 | 1 min 37 s |
| `No_gone` | all but `gone` | `CallsEnd` fails | 365,146 | 2 min 11 s |
| `No_gone_Zombie` | all but `gone` | `StaysEnded` fails | 232 | 7 s |
| `No_guild` | all but `guild`: 1 call, a new session | `WaitsForGuild` fails | 144 | 6 s |
| `No_halves` | all but `halves`: 2 calls, no faults | `HonestMove` fails | 3,453 | 6 s |
| `No_halves_Join` | all but `halves` | `NoMissedAnswer` fails | 25,493 | 7 s |
| `No_handler` | all but `handler` | `StaysEnded` fails | 1,322 | 7 s |
| `No_joining` | all but `joining` | `StaysEnded` fails | 43 | 6 s |
| `No_kept` | all but `kept`: 1 call, a new session | `Vanishes` fails | 2,572 | 6 s |
| `No_late` | all but `late` | `Settles` fails | 13,145 | 18 s |
| `No_movestate` | all but `movestate` | `Settles` fails | 347,350 | 1 min 23 s |
| `No_older` | all but `older` | `KeepsRequest` fails | 124,696 | 15 s |
| `No_oldpython` | all but `oldpython` | `NothingLeft` fails | 201 | 5 s |
| `No_outlast` | all but `outlast`: 1 call, a new session | `EndsForAReason` fails | 1,404 | 5 s |
| `No_pending` | all but `pending` | `HonestMove` fails | 2,739 | 6 s |
| `No_persist` | all but `persist`: 2 calls, a new session | `EndsForAReason` fails | 138,909 | 11 s |
| `No_rejoin` | all but `rejoin` | `KeepsMoves` fails | 348 | 7 s |
| `No_rejoin_Endless` | all but `rejoin` | `Settles` fails | 42,257 | 16 s |
| `No_restart` | all but `restart` | `NoFalseCancel` fails | 5,023 | 6 s |
| `No_shutdown` | all but `shutdown` | `QuickExit` fails | 328 | 6 s |
| `No_silent` | all but `silent` | `HonestMove` fails | 131 | 5 s |
| `No_stale` | all but `stale` | `NoStaleKick` fails | 20,798 | 7 s |
| `No_swallow` | all but `swallow` | `CancelArrives` fails | 357 | 7 s |
| `No_target` | all but `target`: 2 calls, a new session | `WhereWanted` fails | 185,738 | 30 s |
| `No_wiped` | all but `wiped`, server events can pass leaves | `NoFalseTimeout` fails | 275,506 | 20 s |

All gave the expected result, on a shared PC with 2 to 7 workers and `-lncheck final`. Where a property fails, TLC stops early,
and the number of states varies a little between runs. Every bug's config leaves out that one fix only. `Session22` was run as
five configs at the same time, one for each of its `PROPERTIES`. The time is that of the longest.

`Session22All` takes every step of the model at least once. In `AsWritten` without properties, four steps never happen, besides
those of a new gateway session: three exist only with the fixes, and one needs two faults.

## Commands

From this folder, with `tla2tools.jar`:

    java -cp tla2tools.jar tlc2.TLC -lncheck final -config VoiceClientApi.cfg VoiceClientApi.tla

Add `-coverage 1` to count how often each step was taken. `-lncheck final` checks the last three properties once, at the
end.

## Tests

`tests/test_voice_client.py` has a section for each bug, with at least one test that fails without the fix. The one for
`oldpython` fails that way on Python 3.10, and on newer versions for `connect(timeout=None)`. Only the two sockets are fake
(`tests/fakes`): `Client`, `Guild` and everything in `voice_state.py` is the real code. Time passes by
itself, so a timeout of 30 s takes no time.

- 449 tests pass on Python 3.14, and one is skipped, because it's about `asyncio.wait_for` before 3.12. On 3.10, all 450
  pass.
- With one piece of the fixes removed, some test fails, for each of 114 pieces in `discord/`. Two of them, which put
  `asyncio.wait_for` back, are only noticed before Python 3.12. The same goes for 63 pieces of the fixes for `kept` and
  `persist`, together with `tests/test_voice_new_session.py`.

## What the model covers

One guild, two channels, and tasks that call `connect()`, `move_to()` (with and without a timeout), `disconnect()` (with
and without `force`) and `Client.close()` on any client they still have. asyncio switches tasks only where an `await`
really waits, so one step of the model is what the library does between two of those. Any call can be cancelled wherever
it waits, except while the bot shuts down.

These can go wrong: a moderator kicks, moves or mutes the bot; the voice server changes; a voice websocket closes; the
voice server rejects a handshake, with or without a code that forbids reconnecting, or can't be reached; the gateway
can't send; Discord ignores a join or a move; a send returns only after the answer has come. Discord may or may not
close the old websocket after a move.

A new gateway session (`SessionEnds`) can come at any moment. The events on their way are lost, and the voice websocket
closes or stays open. The library first sends into nothing (`silent`), then notices (`away`). READY and the guild come
one after the other. The channel can be gone by then. Discord may have the bot in voice in the old session for longer,
where somebody can move it (`ghost`). `VoiceSessions.tla` in [`ready-chunking`](../ready-chunking/README.md) has several
guilds and shards, and a call is one step there.

`Order` says in which order the two events of a join or a move can arrive: `"state"` first, `"either"` one first,
`"any"`, where those of two moves can also mix, or `"pass"`, where a server event can also arrive before the state event
of a leave that came before it.

`Fixed` names the bugs that are treated as fixed. `{}` is the original library.

**Bounds.** Two tasks and two clients: every bug in the model needs at most two of each. `MaxOps` is the number of calls
and `MaxFaults` that of things that go wrong. Passing at some bounds says nothing about larger ones: a `move_to()` that
forgot its request as soon as an event named the same channel passed with three calls and one fault and with four calls
and none, and broke `HonestMove` only with three calls and two faults, or five calls and none. The safety properties
pass at both of those now, the five calls being joins and moves only, and with four calls and one fault. `Safety32`,
`Safety41`, `Moves50` and `ThreeClients` only have the state event first (`Order = "state"`), because the other orders
multiply the states. Not tried: other orders at those sizes, four calls with two faults, five calls with faults or with
`disconnect()` or `close()`, and `CallsEnd`, `Settles` and `Vanishes` beyond the first five configs, `Passing21`,
`Session21` and `Session22`. New sessions were only tried with the bounds in the table.

## Assumptions TLC doesn't check

- Discord's state events arrive in the order in which things happened, and so do its server events. A move to another
  channel always brings one of each, and neither is overtaken by the leave after it. Beyond that, the model with `Order
  = "pass"` lets the two kinds arrive in any order. A server event without an endpoint is left out: the library ignores
  it and waits for the next.
- Discord documents no order for the state events and the server events. On the real Discord, with one bot in an empty
  channel on 2026-12-30, a join brought the state event first in 12 of 12 tries. A leave and a join sent back to back
  brought the state event of the leave, the state event of the join, then the server event, also in 12 of 12. So a server
  event that passes a leave wasn't seen. That doesn't show that it can't happen, and moves and voice server changes
  weren't measured. The fixes and the model allow every order of the two kinds.
- Joining the channel the bot is in already brings a state event but no server event. Leaving when it isn't in voice
  brings nothing. This was not checked against the real Discord.
- Timeouts, and the 1 to 7 s sleep after a rejected first handshake, are longer than events take to arrive.
- The sleeps before reconnecting grow (`ExponentialBackoff` does that), so at some point one outlasts the events that are
  on their way.
- What can go on does go on, and a handshake that stays possible works in the end. Nothing forces a call or a fault.

- The library notices that the gateway is gone before anything times out. If it takes longer, a `connect()` ends with
  `TimeoutError`, and every other client tries again.
- If a new session joins while Discord still has the bot in voice in the old one, Discord names a voice server, as for any
  join. The end of the old session then brings nothing. A leave by the new session does nothing, either. All three were
  [measured](../discord-behaviour.md#when-the-gateway-session-ends), the first two for the same channel and for another one.
- The state events of an old session have its ID, also when somebody moves the bot in that session after the new one began.
  The ID was measured for moves, leaves and kicks, but not in that moment.
- What the library sends gets to Discord before a timeout, unless the gateway is away. On the real Discord, the library
  sends at most 110 requests per minute on one connection. A join in a new session or after a lost voice connection waits
  until it may send, so its timeout doesn't run meanwhile. `test_many_calls_come_back_despite_the_send_limit` and
  `test_a_reconnecting_call_waits_for_the_send_limit_outside_of_its_timeout` test that. The model has no send limit.
- In the model, `hold` keeps such a join from failing while the gateway is away. After a lost voice connection, the code
  tries the join and fails, and then leaves again.

## Looked like bugs, but aren't

- **A client that reconnects forever.** Each attempt can use the token of a server event from before the last leave, and
  be rejected. That needs every sleep to be shorter than the events' way, and the sleeps grow. One attempt can be lost
  this way.
- **`connect()` says "Already connected" while an old client is still disconnecting.** That is intended: there is one
  client per guild. Waiting for `disconnect()` avoids it.
- **`move_to()` without a timeout waits as long as the client reconnects.** That is what no timeout means.
- **A move that times out may still happen.** The documentation says so.

## Left out

- The DAVE encryption session, the audio player and the thread that reads packets. Each has its own model.
- What makes an open websocket close, and which close codes the runner reconnects for. The tests of `codes` check each code, on
  an open connection and in a handshake.
- `connect()` while `Client.close()` runs, and `Client.close()` called twice.
- Channels that aren't cached, changing the guild, and deleting the channel other than between two sessions.
- Several guilds. They share nothing but the gateway and its rate limit. `VoiceSessions.tla` has several.
