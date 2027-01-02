"""How fast a client sends to the gateway. Discord documents a limit of 120 messages in 60 seconds, and the fake closes the
connection for more.

specs/gateway-limiter has the same rules as a model.
"""

from __future__ import annotations

import asyncio
import random

import pytest

import discord
from discord.gateway import DiscordWebSocket, GatewayRatelimiter, reserved_send
from fakes import payloads
from fakes.clock import fake_clock
from state_world import World

NEVER = float('inf')


def schedule(asks, count, per):
    """When each message goes out, for (when it's asked for, when its sender is cancelled), in the order of the asking.

    As in the model: one after the other, and at most `count` in `per` seconds, wherever those seconds begin.
    """
    out = []
    for asked, cancelled in asks:
        when = max([asked, *out[-1:], *(t + per for t in out[-count:][:1] if len(out) >= count)])
        if when < cancelled:
            out.append(when)
    return out


async def sent(limiter, asks):
    """What the limiter makes of the same."""
    loop = asyncio.get_running_loop()
    out, tasks = [], []

    async def send():
        await limiter.block()
        out.append(loop.time())

    # Timers of the same moment fire in any order, so one task goes through all of it
    steps = [(asked, True, i) for i, (asked, _) in enumerate(asks)] + [(end, False, i) for i, (_, end) in enumerate(asks)]
    for when, asks_now, i in sorted(steps, key=lambda step: step[0]):
        if when == NEVER:
            break
        if when > loop.time():
            await asyncio.sleep(when - loop.time())
        if asks_now:
            tasks.append(loop.create_task(send()))
        else:
            tasks[i].cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    assert not limiter.lock.locked()
    return out


@pytest.mark.parametrize('seed', range(200))
def test_messages_go_out_as_in_the_model(seed):
    rng = random.Random(seed)
    count, per = rng.randint(1, 5), rng.choice([1.0, 7.5, 60.0])
    asks = []
    now = 0.0
    for _ in range(rng.randint(1, 40)):
        now += rng.choice([0.0, rng.random() * per / count, rng.random() * per * 1.5])
        asks.append((now, now + rng.random() * per * 2 if rng.random() < 0.3 else NEVER))

    @fake_clock
    async def scenario():
        return await sent(GatewayRatelimiter(count, per), asks)

    times = scenario()
    assert times == pytest.approx(schedule(asks, count, per))
    assert all(later - first > per - 1e-6 for first, later in zip(times, times[count:]))


@fake_clock
async def test_the_message_that_waited_counts():
    times = await sent(GatewayRatelimiter(20, 60.0), [(0.0, NEVER)] * 100)
    assert times == pytest.approx([60.0 * (i // 20) for i in range(100)])


@fake_clock
async def test_a_minute_that_ends_gives_no_second_burst():
    asks = [(0.0, NEVER)] + [(59.0, NEVER)] * 19 + [(61.0, NEVER)] * 20
    times = await sent(GatewayRatelimiter(20, 60.0), asks)
    assert times == pytest.approx([0.0] + [59.0] * 19 + [61.0] + [119.0] * 19)


@pytest.mark.parametrize('seconds', [-3600, -30, 30, 3600])
@fake_clock
async def test_setting_the_wall_clock_changes_nothing(seconds):
    limiter = GatewayRatelimiter(3, 60.0)
    loop = asyncio.get_running_loop()
    for _ in range(3):
        await limiter.block()
    await asyncio.sleep(10)
    loop.wall_offset += seconds
    assert limiter.is_ratelimited() and limiter.get_delay() == pytest.approx(50)
    await limiter.block()
    assert loop.time() == pytest.approx(60)


@fake_clock
async def test_asking_for_the_delay_uses_nothing_up():
    limiter = GatewayRatelimiter(1, 60.0)
    for _ in range(5):
        assert limiter.get_delay() == 0 and not limiter.is_ratelimited()
    await limiter.block()
    assert limiter.get_delay() == 60 and limiter.is_ratelimited()
    await asyncio.sleep(60)
    assert limiter.get_delay() == 0 and not limiter.is_ratelimited()


@fake_clock
async def test_a_timer_that_ends_early_lets_no_message_through(monkeypatch):
    """asyncio's timers can, by the resolution of its clock. That's 16 ms on Windows."""
    limiter = GatewayRatelimiter(1, 60.0)
    loop = asyncio.get_running_loop()
    await limiter.block()
    sleep = asyncio.sleep
    early = iter([0.015])
    monkeypatch.setattr(asyncio, 'sleep', lambda delay: sleep(delay - next(early, 0)))
    await limiter.block()
    assert loop.time() == pytest.approx(60)


class Sender(DiscordWebSocket):
    def __init__(self, count, per):
        self._rate_limiter = GatewayRatelimiter(count, per)


@pytest.mark.parametrize('seed', range(200))
def test_reserved_messages_keep_the_limit(seed):
    """Some wait in line before there is a message, and use their turn later or not at all."""
    rng = random.Random(seed)
    count, per = rng.randint(1, 5), 60.0

    @fake_clock
    async def scenario():
        loop = asyncio.get_running_loop()
        ws = Sender(count, per)
        out = []

        async def send(asked, holds, drops):
            await asyncio.sleep(asked)
            if holds is not None:
                reserved_send.set(await ws.reserve_send())
                await asyncio.sleep(holds)
                if drops:
                    return
            before = loop.time()
            await ws._wait_to_send('')
            out.append(loop.time())
            if holds is not None and holds < per:
                assert loop.time() == before  # It has waited already
            assert not ws.has_reserved_send()

        await asyncio.gather(
            *(
                send(
                    rng.random() * per * 4,
                    rng.choice([None, 0.0, rng.random() * per, rng.random() * per * 3]),
                    rng.random() < 0.2,
                )
                for _ in range(rng.randint(1, 30))
            )
        )
        return out

    times = scenario()
    assert times == sorted(times)
    assert all(later - first > per - 1e-6 for first, later in zip(times, times[count:]))


@fake_clock
async def test_a_reserved_message_is_for_one_connection_and_goes_out_once():
    ws, other = Sender(2, 60.0), Sender(1, 60.0)
    loop = asyncio.get_running_loop()
    await other._wait_to_send('')
    reserved_send.set(await ws.reserve_send())
    assert ws.has_reserved_send() and not other.has_reserved_send()

    async def copy_of_the_context():
        await ws._wait_to_send('')
        return loop.time()

    first, second = asyncio.create_task(copy_of_the_context()), asyncio.create_task(copy_of_the_context())
    await asyncio.sleep(1)
    assert not ws.has_reserved_send()
    await asyncio.create_task(copy_of_the_context())
    assert [await first, await second, loop.time()] == pytest.approx([0, 0, 60])


@fake_clock
async def test_a_task_that_gives_up_its_turn_holds_nobody_up():
    ws = Sender(1, 60.0)
    await ws._wait_to_send('')
    gives_up = asyncio.create_task(ws.reserve_send())
    await asyncio.sleep(1)
    next_one = asyncio.create_task(ws._wait_to_send(''))
    await asyncio.sleep(1)
    gives_up.cancel()
    await next_one
    assert asyncio.get_running_loop().time() == pytest.approx(60)


@pytest.mark.parametrize('shards', [None, 1])
@fake_clock
async def test_a_call_that_joins_again_gets_its_turn(shards):
    """Another task of the program uses the limit up, without a pause, for ten minutes."""
    pytest.importorskip('nacl')
    channels = [payloads.channel(20, type=2, bitrate=64000, user_limit=0)]
    async with World(1, shards=shards) as w:
        loop = asyncio.get_running_loop()
        joins = []  # (when, whether it's a join). Discord answers none.

        def voice(data):
            joins.append((loop.time(), data['channel_id'] is not None))
            return []

        w.gateway.voice = voice
        await w.log_in(channels=channels)
        client = discord.VoiceClient(w.client, w.client.get_channel(20))
        w.state._add_voice_client(1, client)
        client._connection._deadline = None  # As after connect()
        await w.new_session()
        await asyncio.sleep(61)

        async def load():
            while True:
                await w.ws().request_chunks(1, user_ids=[1], limit=0)

        traffic = [asyncio.create_task(load()) for _ in range(3)]
        await asyncio.sleep(1.3)  # Something that looks every half a second never does so in the moment that there is room.
        assert w.ws().is_ratelimited()
        await w.up(1, channels=channels)
        back = loop.time()
        await asyncio.sleep(600)
        for task in traffic:
            task.cancel()
        await asyncio.gather(*traffic, return_exceptions=True)
        assert joins[0][0] - back < 61 and not w.gateway.violations
        # Its timeout starts when the join goes out, and a leave follows only then. Each has to wait in line.
        assert [joined for _, joined in joins] == [True, False] * (len(joins) // 2) + [True] * (len(joins) % 2)
        assert len(joins) > 6
        for (start, joined), (end, _) in zip(joins, joins[1:]):
            assert end - start >= 30 - 1e-6 if joined else end - start < 61
        await client.disconnect()


@pytest.mark.parametrize('shards', [None, 1])
@fake_clock
async def test_discord_keeps_the_connection_of_a_busy_client(shards):
    """One message long before the others, a burst at the end of its minute, and one right after that minute."""
    async with World(shards=shards) as w:
        loop = asyncio.get_running_loop()
        times = []

        async def note(wire):
            times.append(loop.time())

        await asyncio.sleep(120)  # The login is no longer counted
        w.behave(intercept=note)
        wire, ws = w.wire(), w.ws()

        def send():
            return ws.request_chunks(1, 'u', limit=1)

        await send()
        await asyncio.sleep(59)
        bursts = [asyncio.create_task(send()) for _ in range(109)]
        await asyncio.sleep(2)
        bursts += [asyncio.create_task(send()) for _ in range(300)]
        await asyncio.gather(*bursts)
        await w.flush()
        assert w.wire() is wire and not w.gateway.violations and len(times) == 410
        assert all(later - first > 60 - 1e-6 for first, later in zip(times, times[110:]))
