"""What `guild.me` shows if calls of change_presence() overlap.

aiohttp now and then waits at the end of a send until its buffer is empty. A later send can return before that.
"""

from __future__ import annotations

import asyncio
import json
import random
from unittest import mock

import pytest

import discord
from fakes.clock import fake_clock, settle
from state_world import World, finishes

IDLE, DND, ONLINE = discord.Status.idle, discord.Status.dnd, discord.Status.online
both_clients = pytest.mark.parametrize('shards', [None, 1])


def slow_send(w, status):
    """Discord gets this presence at once, but its send returns only when the event is set."""
    release = asyncio.Event()

    async def intercept(wire):
        last = wire.conn.received[-1]
        if last['op'] == 3 and last['d']['status'] == str(status):
            await release.wait()

    w.behave(intercept=intercept)
    return release


async def change(w, status):
    """Start a call, and let it get as far as it can."""
    task = asyncio.create_task(w.client.change_presence(status=status, activity=discord.Game(str(status))))
    await settle()
    return task


def assert_shown(w, status):
    """Discord has this presence, and the library says so."""
    me = w.client.get_guild(1).me
    assert w.wire().conn.session.presence['status'] == str(status)
    assert (me.status, me.activity) == (status, discord.Game(str(status)))


@both_clients
@fake_clock
async def test_later_presence_returns_first(shards):
    async with World(1, shards=shards) as w:
        await w.log_in()
        release = slow_send(w, IDLE)
        first = await change(w, IDLE)
        await (await change(w, DND))
        release.set()
        await first
        assert_shown(w, DND)


@both_clients
@fake_clock
async def test_later_presence_is_still_being_sent(shards):
    """The earlier call is over first, and the later one decides in the end."""
    async with World(1, shards=shards) as w:
        await w.log_in()
        release = slow_send(w, DND)
        await (await change(w, IDLE))
        assert_shown(w, IDLE)
        second = await change(w, DND)
        release.set()
        await second
        assert_shown(w, DND)


@both_clients
@fake_clock
async def test_later_presence_is_lost_with_the_connection(shards):
    """Discord got the first one, whose send returned while the second one was still on its way."""
    async with World(1, shards=shards) as w:
        await w.log_in()
        release = slow_send(w, IDLE)
        first = await change(w, IDLE)
        lost = asyncio.Event()

        async def stuck(data):
            await lost.wait()
            raise ConnectionResetError

        with mock.patch.object(w.ws().socket, 'send_str', stuck):
            second = await change(w, DND)
            release.set()
            await first
            lost.set()
            with pytest.raises(ConnectionResetError):
                await second
        await w.reconnect()
        assert_shown(w, IDLE)


@both_clients
@fake_clock
async def test_later_call_that_is_cancelled_before_its_turn_changes_nothing(shards):
    """Both calls wait for the limit on sending. Only the first one gets through."""
    async with World(1, shards=shards) as w:
        await w.log_in()
        w.use_up_rate_limit()
        first, second = await change(w, IDLE), await change(w, DND)
        second.cancel()
        assert await finishes(first) and second.cancelled()
        assert_shown(w, IDLE)


@both_clients
@fake_clock
async def test_cancelled_call_leaves_nothing_for_the_next_send_of_its_task(shards):
    async with World(1, shards=shards) as w:
        await w.log_in()
        release = slow_send(w, IDLE)
        first = await change(w, IDLE)
        w.use_up_rate_limit()
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(w.client.change_presence(status=DND), 1)
        await w.ws().request_chunks(1, 'u', limit=1)  # Another message of this task
        release.set()
        await first
        assert_shown(w, IDLE)


@both_clients
@pytest.mark.parametrize('again', ['reconnect', 'new session', 'reopen'])
@fake_clock
async def test_send_from_an_old_connection_returns_late(shards, again):
    """If a connection is closed while a send waits for its buffer, aiohttp can let the send return without an error."""
    async with World(1, shards=shards) as w:
        await w.log_in()
        release = slow_send(w, IDLE)
        first = await change(w, IDLE)
        if again == 'reconnect':
            await w.reconnect()
        elif again == 'new session':
            await w.new_session()
            await w.log_in()
        else:
            await w.reopen()
            await w.log_in()
        await (await change(w, DND))
        release.set()
        await first
        assert_shown(w, DND)


@both_clients
@pytest.mark.parametrize('ends', ['before the login', 'during the login'])
@fake_clock
async def test_send_returns_while_another_login_fails(shards, ends):
    """Discord got the presence before the connection broke. Its session goes on, because the login that should replace it gets no READY."""
    async with World(1, shards=shards) as w:
        await w.log_in()
        release = slow_send(w, IDLE)
        call = await change(w, IDLE)
        resumed, wires = w.seen['resumed'], len(w.server.wires)
        w.next(refuse=503)
        w.next(hold={'READY'})
        await w.wire().abort()
        if ends == 'before the login':
            release.set()
            await call
        await w.until(lambda: len(w.server.wires) > wires and w.server.wires[-1].held)
        release.set()
        await call
        await w.server.wires[-1].abort()
        await w.until(lambda: w.seen['resumed'] > resumed)
        assert_shown(w, IDLE)
        await w.join(2)
        assert w.client.get_guild(2).me.status == IDLE


@fake_clock
async def test_each_shard_has_its_own_order():
    """The first call for all shards is stuck at shard 0. The newer presence of shard 0 stays, and shard 1 still gets its own."""
    other = 1 << 22
    async with World(1, other, shards=2) as w:
        await w.log_in()
        release = slow_send(w, IDLE)
        first = await change(w, IDLE)
        await w.client.change_presence(status=DND, shard_id=0)
        release.set()
        await first
        assert [w.client.get_guild(id).me.status for id in (1, other)] == [DND, IDLE]
        assert [w.wire(shard).conn.session.presence['status'] for shard in (0, 1)] == ['dnd', 'idle']


@both_clients
@fake_clock
async def test_debug_events(shards):
    """A client with these has another method for sending."""
    async with World(1, shards=shards, enable_debug_events=True) as w:
        await w.log_in()
        release = slow_send(w, IDLE)
        first = await change(w, IDLE)
        await (await change(w, DND))
        release.set()
        await first
        assert_shown(w, DND)


@both_clients
@pytest.mark.parametrize('seed', range(40))
@fake_clock
async def test_random_slow_sends(shards, seed, monkeypatch):
    """Sends end in any order, also long after their connection.

    `guild.me` is what others see, unless a send on the present connection goes on, or nobody has told the library how one ended.
    """
    rng = random.Random(seed)
    sends = []  # Those that haven't ended, each with its connection

    async with World(1, shards=shards) as w:
        await w.log_in()
        send_str = type(w.wire()).send_str

        async def slow(wire, data):
            await send_str(wire, data)
            if json.loads(data)['op'] == 3 and rng.random() < 0.6:
                sends.append((ended := asyncio.Event(), wire))
                await ended.wait()
                if wire is not w.wire() and rng.random() < 0.5:
                    raise ConnectionResetError

        monkeypatch.setattr(type(w.wire()), 'send_str', slow)
        calls = []
        unknown = -1  # Nobody knows what became of the call before this one. A later one that arrives ends that

        def on_their_way():
            return any(wire is w.wire() for _, wire in sends)

        for i in range(80):
            what = rng.random()
            if what < 0.45:
                calls.append(asyncio.create_task(w.client.change_presence(activity=discord.Game(str(len(calls))))))
            elif what < 0.75 and sends:
                sends.pop(rng.randrange(len(sends)))[0].set()
            elif what < 0.8 and (running := [call for call in calls if not call.done()]):
                if on_their_way():
                    unknown = len(calls)
                rng.choice(running).cancel()
            elif what < 0.85:
                if on_their_way():
                    unknown = len(calls)
                await w.reconnect(failed_login=what < 0.82)
            elif what < 0.87:
                await w.new_session()
                await w.up(1)
                unknown = -1
            else:
                await asyncio.sleep(rng.choice([1, 7, 21]))
            await settle()
            activities = (w.wire().conn.session.presence or {}).get('activities')
            seen = activities[0]['name'] if activities else None
            if not on_their_way() and (unknown == -1 or seen is not None and int(seen) >= unknown):
                unknown = -1
                shown = w.client.get_guild(1).me.activity
                assert (shown and shown.name) == seen
        while sends:
            sends.pop()[0].set()
            await settle()
        monkeypatch.undo()
        await asyncio.wait(calls)
        for call in calls:
            assert call.cancelled() or call.exception() is None or isinstance(call.exception(), ConnectionResetError)
