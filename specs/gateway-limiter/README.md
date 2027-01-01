# The limit on sending to the gateway

A TLA+ model of `GatewayRatelimiter` in `discord/gateway.py`. TLC, the TLA+ model checker, tries every order in which the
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
