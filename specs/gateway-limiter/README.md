# The limit on sending to the gateway

A TLA+ model of `GatewayRatelimiter` in `discord/gateway.py`. A second module has the limit on [changes of the presence](#changes-of-the-presence). TLC, the TLA+ model checker, tries every order in which the
tasks that send, the heartbeat and the clocks can act.

The model finds three bugs in the library at commit `30d6a542`. Each was reproduced with the real library. With the fixes
described [below](#fixes), TLC finds no error within the limits listed under [Results](#results).

The library here has all of these fixes. `tests/test_gateway_limiter.py` compares it with the rules of the model.

A second module, [`BackgroundSends`](#messages-in-the-background), is about messages that let all others go first.

## How it works

- Discord [documents](https://docs.discord.com/developers/events/gateway#rate-limiting) a limit of 120 messages per connection every
  60 seconds. A client that sends more is "immediately disconnected", with close code 4008. One run on the real Discord
  [didn't show that](#assumptions-that-tlc-doesnt-check).
- Everything that the client sends, except heartbeats, first awaits `GatewayRatelimiter.block()`. That lets 110 messages through
  in 60 seconds. The other ten are for heartbeats, which don't wait.
- The limiter remembers when each of the last 110 messages went out. If the oldest of them is less than 60 seconds old, the task
  sleeps until it isn't. It has a lock meanwhile, so all others wait behind it.
- Before the [fixes](#fixes), the limiter counted the messages in a **window** of 60 seconds. The next window began with the first
  message after the end of the last one. If the window was full, the task slept until its end.

## What is modeled

| Part of the model | Code |
| --- | --- |
| `Window` | `get_delay()` at commit `30d6a542` |
| `Sliding` | `get_delay()` with the fix for `WindowEdge` |
| `Asks`, `Locks`, `Wakes`, `Cancelled` | `block()`, and a caller that is cancelled while it waits |
| `Heartbeat` | `DiscordWebSocket.send_heartbeat`, which goes around the limiter |
| `ClockIsSet` | the wall clock of the computer is set forward or back. `time.time()` follows it, and `asyncio.sleep()` doesn't. |

An action is what one task does between two `await`s that suspend. Time goes in ticks. The model stores ages instead of dates, so a
run can go on forever. The constant `Fixed` names the bugs that are treated as fixed.

## Properties

| Property | In plain words |
| --- | --- |
| `WindowHolds` | The limiter never lets more messages through in one of its windows than it means to. |
| `LimitHolds` | Nor in any 60 seconds, wherever they begin. |
| `DiscordAccepts` | Together with the heartbeats, Discord never gets more than it allows, if the limit leaves room for the heartbeats. |
| `WaitIsBounded` | The next message in turn waits for 60 seconds at most. |
| `NoNeedlessWait` | A message waits only if the last 60 seconds were full. |
| `EverybodyGoes` (liveness) | Every message goes out, unless its sender is cancelled. |

Liveness needs fairness: time goes on, tasks run, and `asyncio.Lock` serves in turn.

## Bugs

| Bug | What happens | Trigger | Property | Severity |
| --- | --- | --- | --- | --- |
| `FreeAfterWait` | A message that had to wait isn't counted, so each new window lets 111 through. If a message comes exactly at the end of the window, it isn't counted either, and neither are all others in that moment. | More than 110 messages in 60 seconds. | `LimitHolds` | low |
| `WallClock` | The client sends nothing until the clock has caught up, for example for an hour. | The computer's clock is set back while the window is full. | `WaitIsBounded` | medium |
| `WindowEdge` | Up to 220 messages go out within moments. Discord allows 120. | One message, a burst right before the end of its window, and another one right after. | `LimitHolds`, `DiscordAccepts` | medium |

`FreeAfterWait` alone doesn't reach Discord's limit.

## Fixes

| Bug | Fix |
| --- | --- |
| `FreeAfterWait` | Look again after the sleep, and count every message. |
| `WallClock` | Use `time.monotonic()`. |
| `WindowEdge` | Remember when each of the last 110 messages went out. Wait until the oldest is 60 seconds old. |

## A voice client that joins again

`Rejoin.tla` extends the model by one more sender: a voice client that joins again, after a new gateway session or a lost voice
connection. It was the only one that didn't wait in line. It looked every half a second whether there is room, so that the
timeout of its join didn't run while the join waited, and so that no join went out that had become wrong meanwhile. If
others send as much as they may, they take each free place at once, and it never sees one.

Now it waits in line before there is a message (`reserve_send`). When its turn comes, it looks again whether it may join, and
then the message goes out at once. The limiter counts that message from when it goes out, not from when its turn came.

| Property | In plain words |
| --- | --- |
| `ItJoins` (liveness) | The client joins in the end, whatever the others send, once its guild stays. |
| `JoinsInTime` | It doesn't join while the guild or the session is gone. |
| `OthersGo` (liveness) | The others get their turn as well. |

| Config | Rule | Result | Distinct states |
| --- | --- | --- | --- |
| `Rejoin.cfg` | in line, and counted from when it goes out | no error | 30,484 |
| `RejoinLooks.cfg` | looks now and then, as at commit `42bdac57` | `ItJoins` fails | 5,672 |
| `RejoinCountsEarly.cfg` | in line, but counted from when its turn came | `LimitHolds` fails | 9,969 |

Run them like the others, with `Rejoin.tla` as the module. The limit is 2 messages in 4 ticks with 3 other senders. The
client takes up to 2 ticks between its turn and its message.

Severity: high for a call on a shard that is always busy. Only 110 messages a minute, one after the other without a pause,
bring it about, for example a program that asks for members all the time. Any other call only comes back later than before
if something was in line before it.

## Results

Run from this directory, with `tla2tools.jar` from the TLA+ tools in it:

```
java -cp tla2tools.jar tlc2.TLC -config GatewayLimiter.cfg -lncheck final -coverage 1 GatewayLimiter.tla
```

The limit is 2 messages in 4 ticks with 3 senders, a heartbeat every 3 ticks, and a clock that is set once by 3 ticks.

| Config | What is fixed | Result | Distinct states |
| --- | --- | --- | --- |
| `GatewayLimiter.cfg` | all | no error | 3,808 (all) |
| `Larger.cfg` | all; 3 messages in 6 ticks, 5 senders, safety only | no error | 13,680 (all) |
| `AsWritten.cfg` | nothing | `WindowHolds` fails | 1,001 |
| `FreeAfterWait.cfg` | all but this one | `LimitHolds` fails | 3,394 |
| `WallClock.cfg` | all but this one | `WaitIsBounded` fails | 627 |
| `NeedlessWait.cfg` | all but `WallClock` | `NoNeedlessWait` fails | 5,150 |
| `WindowEdge.cfg` | all but this one | `WindowHolds` holds, `LimitHolds` fails | 2,825 |
| `WindowEdgeDiscord.cfg` | all but this one | `DiscordAccepts` fails | 4,817 |
| `LockNeverComes.cfg` | all, but the lock need not ever be handed out | `EverybodyGoes` fails | 3,808 |
| `Coverage.cfg` | nothing, checks only `TypeOK` | no error | 41,544 (all with at most 4 messages in 4 ticks) |

Each run takes about 10 seconds. "(all)" means that TLC visited every state that the model can reach. A run that
breaks a property stops there, so its number of states varies a little between runs. `Coverage.cfg` takes every
action. Without the fixes there is no limit to what goes out at the very end of a window, so that config has a bound.

## Changes of the presence

Discord takes 5 changes of a bot's presence in 20 seconds from each session, and ignores more
[without an error](../discord-behaviour.md#presence). Its 20 seconds begin with the first change. The library sent them all. So the last one could get lost,
and `guild.me` showed a presence that nobody saw. `PresenceRatelimiter` in `discord/gateway.py` now keeps to that limit, and `PresenceLimiter.tla` is its model.

- At most 5 changes go out in any 20.5 seconds. The half second is for the network: the sixth change can travel faster than the first.
- A change waits until there is room. Only the last one that waits is sent. The calls before it return when that is done, or raise its error.
- If the last call is cancelled before it is sent, the one before it is the last one again.
- `GatewayRatelimiter` has a limit of its own, on all messages. Which change goes out is decided when that lets it go, so it is the last one also then.
  A change counts from that moment.
- Each connection passes the limiter on to the next one. A resumed session goes on counting, as at Discord, and a new one starts afresh.
  Calls that wait when a connection is lost are sent on the next one, in their turn. They fail if the client or the shard is closed, or if no
  next one comes.
- A session is new when Discord confirms it with READY, and not before. If the address for resuming answers with a server error (5xx), the library
  logs in on the default one instead. That connection can end before READY, and then the old session is resumed. Its count and its presence are still there.
  A change before the first READY, for example in `on_connect`, counts for the session that READY confirms.
- Nobody opens another connection once the client has begun to close, or `connect()` is over, for example after Ctrl+C, or a shard has stopped for
  good. From then on a call waits only as long as there is a connection that is logged in. `close()` waits for the cleanups of cogs and of the
  translator, and a cleanup can wait for a call, so a call that waits in vain would keep the client open forever. While the connection is there, the
  last presence of a cleanup is still sent. An attempt that was under way can still succeed, and then calls work again.
  If `connect()` is called again and the client isn't closing, it goes on with the limiter, and calls wait for its next connection again.
- `ShardInfo.disconnect()` closes the limiter of that shard, so calls fail until somebody connects it again. They could wait for that, but it may never
  happen, and a call for all shards would wait with them.
- The limiter is closed just before the socket. A call in between raises an error, because nobody would end its wait.
  A client closes both after its voice clients and its translator are done, and until then calls work as usual.
- A change counts even if its send fails, because Discord can have it.
- A send can end long after Discord has the presence, and in another order than it began: aiohttp now and then waits at the end of a send until its buffer
  is empty. It can even end after its connection, with or without an error. `guild.me` gets the presence of a call when its send ends, unless a later
  call was over first, or the shard has another connection by then or is closed.
- With shards, a call goes from one to the next. Calls have numbers, so that one that comes late to a shard doesn't replace the presence of a later call.
  It waits for the send of the later one, and returns or raises its error.
- As far as measured, Discord [tells a bot no presence of its own but that of the login](../discord-behaviour.md#presence), and that only with the
  presences intent. So the limiter remembers the one that `guild.me` shows: that of the login, and then that of each change whose call is over, unless a later one was. It
  replaces the one in `GUILD_CREATE`. Activity and status are the objects that the bot gave, so `Status.invisible` is shown as `invisible`, although
  others see `offline`. `guild.me` gets it when a server arrives (`GUILD_CREATE`), which is
  after the login, when the bot joins it or when its outage ends, when an answer about members replaces `guild.me`, and when an interaction arrives
  before its server. Servers that are there
  already get it from `change_presence()`. Each shard has its own.

| Bug | What happens | Trigger | Property | Severity |
| --- | --- | --- | --- | --- |
| `Unlimited` | Others see an old presence until the next change, and `guild.me` shows the new one. | More than 5 changes in 20 seconds, for example a counter that changes every 3 seconds. | `DoneMeansSeen`, `CacheIsRight` | medium |
| `ByArrival` | One shard has the presence of an earlier call, and the others that of the last one. | `AutoShardedClient.change_presence()` is called again while the first call waits at a shard. | `NeverOlder` | low |
| `ForgetsAtLogin` | The sixth change in 20 seconds gets lost, and `guild.me` of a server that arrives shows the presence of the login. Others see that of the last change. | The address for resuming answers with a server error, the login that replaces it fails before READY, and the old session goes on. | `NothingLost`, `CacheIsRight` | low |
| `LatePresence` | `guild.me` shows an older presence than others see. | `AutoShardedClient.change_presence()` changed `guild.me` only after the last shard. Meanwhile a shard that it has already done gets another presence or a new session, or the client is reopened. | `CacheIsRight`, `OldCallsAreQuiet` | low |
| `OvertakenPresence` | The same, until the next change. | Two calls overlap, and the send of the first one ends last. | `CacheIsRight` | low |
| `PresenceOfOldConnection` | The same in a new session or a reopened client. | The send ends after its connection was replaced. | `CacheIsRight`, `OldCallsAreQuiet` | low |
| `ArrivesEmpty` | `guild.me` shows `offline` and no activity until the next change. | The bot has a presence when a server arrives: from the login, or from a change before that, for example in `on_connect` or before the bot joins the server. | `CacheIsRight` | medium |

| Property | In plain words |
| --- | --- |
| `DoneMeansSeen` | Once a call has returned, others see its presence or that of a later call, as soon as it has arrived. |
| `NothingLost` | Discord ignores nothing of what reaches it. |
| `NeverOlder` | Nobody sees the presence of an earlier call after that of a later one. |
| `CacheIsRight` | `guild.me` shows what others see, once the server has arrived, nothing is on its way, and no send on this connection goes on. |
| `OldCallsAreQuiet` | No call from before the closing changes `guild.me`. |
| `NobodyWaitsForClosed` | Nobody waits for a turn at a client that is closed. |
| `EverybodyReturns` (liveness) | Every call ends. |
| `ClosingEnds` (liveness) | `close()` ends, although a cleanup waits for a call and the connection is lost. |

In the model 2 changes are allowed in 3 ticks, the library waits one tick longer, and a message takes up to one tick. Calls come in any order and
at any time, also during the closing and after it. A closed shard can connect again with the same limiter, as `ShardInfo.connect()` does it. For a client
closed is final: `clear()` and `start()` make a new limiter. Discord ends the session of a shard that the user disconnects, and the library forgets it. So
such a shard logs in again, and only one that lost its connection can resume. `ShardSupervisor.tla` says the same.
A server arrives at any time after READY, and again after an outage. A new session begins without it.
The closing of a client has two steps. First nobody opens another connection, which is also so after Ctrl+C. Then the cleanups run, and only after them
the limiter and the socket are closed. Which calls a cleanup waits for isn't known, so in the model the second step waits for all of them.

| Config | What is different | Result | Distinct states | Time |
| --- | --- | --- | --- | --- |
| `Presences.cfg` | all fixed, 3 calls that can be cancelled, the connection can be closed, and it is lost or opened again once | no error | 1,984,064 (all) | 10 min 55 s |
| `PresencesLarger.cfg` | 5 calls, the connection is lost once but not closed, safety only | no error | 37,442,327 (all) | 16 min 7 s |
| `PresencesCoverage.cfg` | 2 calls and room for 1, only `OutlivesClient` and `CallAfterClose` fixed, checks only `TypeOK`, every action is taken | no error | 449,798 (all) | 12 s |
| `PresencesUnlimited.cfg` | as it was | `DoneMeansSeen` fails | | 3 s |
| `PresencesUnlimitedCache.cfg` | as it was | `CacheIsRight` fails | | 4 s |
| `PresencesByArrival.cfg` | calls have no numbers | `NeverOlder` fails | | 3 s |
| `PresencesArrivesEmpty.cfg` | as it was | `CacheIsRight` fails | | 3 s |
| `PresencesArrivesWithLogin.cfg` | wrong fix where a server that arrives gets the presence of the login, also after a change | `CacheIsRight` fails | | 5 s |
| `PresencesForgetsAtLogin.cfg` | as it was | `NothingLost` fails | | 5 s |
| `PresencesForgetsAtLoginCache.cfg` | as it was | `CacheIsRight` fails | | 5 s |
| `PresencesForgetsEarly.cfg` | wrong fix where the first READY also forgets, so a change before it isn't known any more | `CacheIsRight` fails | | 4 s |
| `PresencesLoginReplaces.cfg` | wrong fix where a login that fails counts as the next connection, so `guild.me` misses a send that ends after it | `CacheIsRight` fails | | 4 s |
| `PresencesLatePresence.cfg` | as it was | `CacheIsRight` fails | | 2 s |
| `PresencesLatePresenceClosed.cfg` | as it was, the client is closed | `OldCallsAreQuiet` fails | | 2 s |
| `PresencesOvertakenPresence.cfg` | as it was | `CacheIsRight` fails | | 2 s |
| `PresencesPresenceOfOldConnection.cfg` | as it was | `CacheIsRight` fails | | 2 s |
| `PresencesPresenceOfOldConnectionClosed.cfg` | as it was, the client is closed | `OldCallsAreQuiet` fails | | 2 s |
| `PresencesForgetsOnResume.cfg` | wrong fix where a resumed session starts a new count | `NothingLost` fails | | 5 s |
| `PresencesCountedEarly.cfg` | wrong fix that counts a change before `GatewayRatelimiter` lets it go | `NothingLost` fails | | 4 s |
| `PresencesReturnsEarly.cfg` | wrong fix where a call returns as soon as a later one waits | `DoneMeansSeen` fails | | 2 s |
| `PresencesForgetsFailure.cfg` | wrong fix where a call that comes late returns at once, although the later one can fail | `DoneMeansSeen` fails | | 4 s |
| `PresencesOutlivesClient.cfg` | wrong fix that goes on waiting after the client is closed | `NobodyWaitsForClosed` fails | | 3 s |
| `PresencesCallAfterClose.cfg` | wrong fix where a call waits that comes between the closing of the limiter and that of the socket | `NobodyWaitsForClosed` fails | | 5 s |
| `PresencesLostInClosing.cfg` | wrong fix where a call waits for the next connection if this one is lost while the client closes | `ClosingEnds` fails | | 9 s |
| `PresencesClosingWhileLost.cfg` | wrong fix where a call goes on waiting if the client closes while it has no connection | `ClosingEnds` fails | | 11 s |
| `PresencesNoExtra.cfg` | wrong fix without the half second | `NothingLost` fails | | 3 s |
| `PresencesStuck.cfg` | `GatewayRatelimiter` never lets anybody through | `EverybodyReturns` fails | | 5 s |

The PC was busy with other work, so the times are longer than they need to be. A run that breaks a property stops there. Its number of states depends
on the number of workers, so it is left out.

`tests/test_presence_limit.py` checks `DoneMeansSeen`, `NeverOlder` and `CacheIsRight` on the real library with random calls, cancellations, pauses, lost connections, logins that fail and new sessions.
`tests/test_presence_order.py` checks `CacheIsRight` while sends end in random orders, also after their connection.
`tests/test_presence_guilds.py` checks `CacheIsRight` while servers arrive, leave and have outages between random calls, lost connections, logins that fail and new sessions.
`tests/test_presence_cleanup.py` checks `ClosingEnds` with Ctrl+C, lost connections, `close()` and calls in random orders.

**Known limits.**

- On a slow network the first changes can arrive more than half a second later than the library sent them. Then the sixth can still be lost.
- Nobody tells the library whether Discord got a presence if its call is cancelled during the send. `guild.me` keeps the old one then,
  also that of a server that arrives later, and even if `GUILD_CREATE` has the new one.
- The same holds if the connection is lost during the send. Discord may have that presence or not. If the send raises an error, `guild.me` keeps the old
  one. If it returns without one before the shard has another connection, `guild.me` shows the new one.
- A call that is made while there is no connection raises an error at once, also if earlier calls still wait. Once there is a new socket, it waits
  until that is logged in, or raises the same error if the client closes.
- In the model nobody connects again for good after the first step of the closing. So it can't see a second `connect()` after one that was
  cancelled. `test_connect_is_called_again` in `tests/test_presence_cleanup.py` has that order.

## Messages in the background

After an outage of many servers the library asks for the members of each. These requests aren't urgent, so each first awaits
`GatewayRatelimiter.wait_for_room()`, and then `block()` like every other message. Only one of them is on its way at a time
(`_send_chunk_request` in `discord/state.py`). The rule:

- At most half of the 110 messages of 60 seconds are from the background.
- It waits until there is a free place among the 110: one that nobody has taken for a second.
- After 60 seconds it stops waiting for a place, and takes its turn. So it gets on even if the bot itself always sends as much as
  it may.

`BackgroundSends.tla` adds such a sender to the model. The other senders can send whenever they want, forever. The lock serves
in turn, like `asyncio.Lock`, and no time passes while a task can run. A tick stands for the second. The constant `Rule` chooses
the rule or a wrong one. With `Steady`, the others send exactly one message in each tick.

| Property | In plain words |
| --- | --- |
| `BackgroundGoes` (liveness) | A message in the background goes out in the end, no matter how much the others send. |
| `RoomIsBounded` | It waits for room for 60 seconds at most. Then it takes its turn. |
| `HalfHolds` | At most half of the messages in any 60 seconds are from the background. |
| `OvertakenOnce` | While another message waits for its turn, at most one from the background goes first. |
| `SteadyNeverWaits` | A bot that sends regularly, and less than the limit, never waits, also not behind a message in the background. |
| `OthersGo` (liveness) | All other messages go out, too. |

The limit is 4 messages in 4 ticks with 2 other senders, or 5 with a steady one.

| Config | Rule | Result | Distinct states |
| --- | --- | --- | --- |
| `Background.cfg` | the one above | no error, also in `LimitHolds`, `DiscordAccepts` and `WaitIsBounded` | 111,099 (all) |
| `BackgroundSteady.cfg` | the same, with a steady sender | no error | 213 (all) |
| `BackgroundCountsAll.cfg` | room only while all messages together are less than half | `BackgroundGoes` fails: a bot that sends half of the limit keeps the background out forever | 57,239 |
| `BackgroundNoEnd.cfg` | waits for a free place without an end | `BackgroundGoes` fails: so does a bot that is always at the limit | 110,881 |
| `BackgroundNoEndRoom.cfg` | the same, with one other sender | `RoomIsBounded` fails | 9,768 |
| `BackgroundNoHalf.cfg` | takes every free place | `HalfHolds` fails | 2,276 |
| `BackgroundNoSecond.cfg` | a place is free at the very end of its 60 seconds | `SteadyNeverWaits` fails: the background takes the place that the steady sender needs in the same moment | 93 |
| `BackgroundCountsEarly.cfg` | counts a message before it waits for its turn | `HalfHolds` fails: it goes out later than it was counted | 112,659 |

Run them like the others, with `BackgroundSends.tla` as the module. `Background.cfg` takes half a minute.

What the model leaves out:

- how long a bot waits that starts to send right after the background has used its half
- a background message that is cancelled, and a connection that is lost. Each connection has a limiter of its own, which starts
  empty.
- several connections. Each has its own queue.

These, and `wait_for_room()` itself, have tests in the section "Ghosts" of `tests/test_guild_cache.py`.

## Assumptions that TLC doesn't check

- Discord counts the messages of any 60 seconds. Its documentation only says "every 60 seconds", which could also mean windows of its
  own. Keeping to any 60 seconds is safe in both cases.
- Discord doesn't count heartbeats differently. The ten that the limit leaves free are enough for a heartbeat every 41 seconds.
- A message reaches Discord when it is sent. If the connection is slow, messages that were sent apart can arrive together.
- Discord disconnects a client that sends too much. That was tried once on the real Discord, with the library before the fixes. It sent
  219 messages in two bursts, two seconds apart, and the connection was still open five seconds later. So the excess is real, and no
  punishment came in that time. The messages were voice state updates of a bot that is in no call. Whether Discord counts those like
  other messages isn't known, nor what happens later or after more tries. With the fixes, 110 messages went out and the others waited.
