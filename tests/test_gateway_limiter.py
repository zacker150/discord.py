"""How fast a client sends to the gateway. Discord documents a limit of 120 messages in 60 seconds, and the fake closes the
connection for more.

specs/gateway-limiter has the same rules as a model.
"""

from __future__ import annotations

import asyncio
import random

import pytest

from discord.gateway import GatewayRatelimiter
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
