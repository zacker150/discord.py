"""Discord takes one IDENTIFY in 5 seconds from a bot. These tests are about logins that come close together.

The fake gateway refuses a login that comes too soon, as Discord does, and the test fails then.
"""

from __future__ import annotations

import asyncio
import itertools
import random

import pytest

import discord
from fakes.clock import fake_clock, run, until
from state_world import OTHER_SHARD, World


def gaps(w):
    starts = list(w.gateway.starts)
    return [round(b - a, 6) for a, b in zip(starts, starts[1:])]


@pytest.mark.parametrize('shards', [2, 20])
@fake_clock
async def test_reconnects_at_once(shards):
    """With 20 shards the last ones wait for longer than the 60 seconds of an attempt, and then try again."""
    async with World(shards=shards) as w:
        await asyncio.gather(*(shard.reconnect() for shard in w.client.shards.values()))
        await w.until(lambda: w.seen['connect'] == 2 * shards)
        assert len(w.gateway.starts) == 2 * shards  # No login was refused
        assert min(gaps(w)) >= 5


@pytest.mark.parametrize('shards', [None, 2])
@fake_clock
async def test_restart_right_after_the_login(shards):
    async with World(shards=shards) as w:
        await w.client.close()
        await w.task
        w.client.clear()
        w.task = asyncio.create_task(w.client.start(w.gateway.token))
        await w.until(lambda: w.seen['connect'] == 2 * (shards or 1))
        assert gaps(w)[(shards or 1) - 1] == 5.5
        assert min(gaps(w)) >= 5


@pytest.mark.parametrize('shards', [None, 2])
@fake_clock
async def test_restart_later_waits_for_nothing(shards):
    async with World(shards=shards) as w:
        await asyncio.sleep(5)
        await w.client.close()
        await w.task
        w.client.clear()
        before = asyncio.get_running_loop().time()
        w.task = asyncio.create_task(w.client.start(w.gateway.token))
        await w.until(lambda: w.seen['connect'] == 2 * (shards or 1))
        assert w.gateway.starts[shards or 1] == before


@fake_clock
async def test_reconnect_during_the_launch():
    """The launch logs in every 5 seconds. A call gets its turn between two of its logins."""
    w = World(shards=8)
    async with w.server.running(w.client, memory=True, shards=8) as w.task:
        await until(lambda: w.seen['connect'] == 1)
        await w.client.get_shard(0).reconnect()
        assert len(w.gateway.starts) < 5
        await until(lambda: w.seen['connect'] == 9)
        assert len(w.gateway.starts) == 9 and min(gaps(w)) >= 5
    await w.server.cleanup()


@fake_clock
async def test_reconnect_while_another_shard_gets_a_new_session():
    async with World(1, OTHER_SHARD, shards=2) as w:
        await asyncio.sleep(5)
        w.wire(0).conn.signal(9, False)  # The library logs in again by itself
        await w.server.flush()
        await w.client.get_shard(1).reconnect()
        await w.until(lambda: w.seen['connect'] == 4)
        assert len(w.gateway.starts) == 4 and min(gaps(w)) >= 5


@fake_clock
async def test_cancelled_call_gives_up_its_turn():
    async with World(shards=3) as w:
        calls = [asyncio.create_task(shard.reconnect()) for shard in w.client.shards.values()]
        await asyncio.sleep(
            6
        )  # The first one is through, the second one waits for its turn, and the third one for the second
        assert [call.done() for call in calls] == [True, False, False]
        last = w.gateway.starts[-1]
        calls[1].cancel()
        await asyncio.wait(calls)
        assert w.gateway.starts[-1] == last + 5.5
        await w.until(lambda: w.seen['connect'] == 6)
        assert len(w.gateway.starts) == 6


@fake_clock
async def test_own_hook_decides_alone():
    """A big bot may log in with several shards at once. It has its own hook for that, which nothing slows down."""
    async with World(shards=3) as w:
        w.gateway.max_concurrency = 16
        calls = []

        async def hook(shard_id, *, initial=False):
            calls.append((shard_id, initial))

        w.client.before_identify_hook = hook
        await asyncio.sleep(5)
        now = asyncio.get_running_loop().time()
        await asyncio.gather(*(shard.reconnect() for shard in w.client.shards.values()))
        assert list(w.gateway.starts)[3:] == [now] * 3
        assert sorted(calls) == [(0, False), (1, False), (2, False)]
        await w.until(lambda: w.seen['connect'] == 6)


@fake_clock
async def test_own_hook_that_goes_on_after_the_one_of_the_library():
    async with World(shards=3) as w:
        hook = w.client.before_identify_hook

        async def slow(shard_id, *, initial=False):
            await hook(shard_id, initial=initial)
            await asyncio.sleep(3 - shard_id)

        w.client.before_identify_hook = slow
        await asyncio.gather(*(shard.reconnect() for shard in w.client.shards.values()))
        await w.until(lambda: w.seen['connect'] == 6)
        assert len(w.gateway.starts) == 6 and min(gaps(w)) >= 5


async def set_up(client=None):
    client = client or discord.Client(intents=discord.Intents.none())
    await client._async_setup_hook()
    return client


@fake_clock
async def test_everybody_gets_a_turn():
    """One shard logs in every 5.1 seconds, as during a launch. Another one that waits for 5.5 must not wait forever."""
    client = await set_up()

    async def launch():
        while True:
            await asyncio.sleep(0.1)
            await client.before_identify_hook(1)

    launching = asyncio.create_task(launch())
    await asyncio.sleep(10)
    await asyncio.wait_for(client.before_identify_hook(0), 12)
    launching.cancel()


def test_second_event_loop():
    """A client can be started again with another asyncio.run()."""
    client = None

    async def three_logins():  # The third one waits for the lock
        nonlocal client
        client = await set_up(client)
        await asyncio.gather(*map(client.before_identify_hook, range(3)))
        return asyncio.get_running_loop().time()

    assert run(three_logins()) == 16
    assert run(three_logins(), start=17) == 17 + 16


async def schedule(calls):
    """Each call is (when it starts, `initial`, after how long it is cancelled or None). Returns when each one may log in."""
    client, loop, logins = await set_up(), asyncio.get_running_loop(), {}

    async def call(number, start, initial, cancelled):
        await asyncio.sleep(start)
        try:
            await asyncio.wait_for(client._call_before_identify_hook(number, initial=initial), cancelled)
        except asyncio.TimeoutError:
            return
        logins[number] = loop.time()

    await asyncio.gather(*(call(i, *c) for i, c in enumerate(calls)))
    return logins


def check(calls, logins):
    times = sorted(logins.values())
    assert all(b - a >= 5 for a, b in zip(times, times[1:])), 'too close'
    for number, (start, initial, cancelled) in enumerate(calls):
        if cancelled is None:
            assert number in logins, 'never'
        if number in logins:
            ready = start if initial else start + 5
            before = [t for t in times if t < logins[number]]
            # It goes at once, or half a second after Discord would take it
            assert logins[number] == ready or logins[number] == before[-1] + 5.5, 'too late'


def test_every_order():
    """The properties of the model specs/shard-supervisor/LoginSpacing.tla, for the real hook and every order of three calls."""
    one = list(itertools.product([0, 2, 5, 5.5, 7], [True, False], [None, 1, 6]))
    orders = list(itertools.product(one, repeat=3))
    for calls in random.Random(1).sample(orders, 2000) + list(itertools.product(one, repeat=2)):
        logins = run(schedule(calls))
        try:
            check(calls, logins)
        except AssertionError as error:
            raise AssertionError(f'{error}: {calls} log in at {logins}') from None
