"""How the client becomes ready: READY, the guilds that follow, their events, on_ready, and close() at any moment."""

from __future__ import annotations

import asyncio
import gc
import sys

import pytest

import discord
from fakes.clock import fake_clock, settle, until
from state_world import BIG, HUGE, OTHER_SHARD, World, guild

either_client = pytest.mark.parametrize('shards', [None, 1])  # Client and AutoShardedClient


@fake_clock
async def test_other_shards_go_on_when_one_starts_over():
    """Shard 0 gets a second READY while shard 1 still loads."""
    async with World(1, OTHER_SHARD, shards=2, guild_ready_timeout=20) as w:
        await w.new_session(0)
        await w.up(1, OTHER_SHARD)
        await asyncio.sleep(60)
        assert w.client.is_ready() and w.count('ready') == 1
        assert w.count('shard_ready', 0) == 1 and w.count('shard_ready', 1) == 1
        assert w.count('guild_available', OTHER_SHARD) == 1


@either_client
@fake_clock
async def test_guild_arrives_while_another_one_loads(shards):
    async with World(1, 2, shards=shards) as w:
        await w.up(1, members=BIG)
        await asyncio.sleep(3)  # After 2 s without a guild, the ready task only waits for the members.
        await w.up(2)
        assert w.count('guild_available', 2) == 1
        await w.answer(w.requests()[0])
        await asyncio.sleep(60)
        assert w.count('ready') == 1
        assert w.count('guild_available', 1) == 1 and w.count('guild_available', 2) == 1


@either_client
@fake_clock
async def test_guild_arrives_as_the_timer_fires(shards):
    """In the iteration of the event loop in which the 2 seconds are over."""
    async with World(1, shards=shards) as w:
        await settle()
        loop = asyncio.get_running_loop()
        w.gateway.available(guild(1))
        timer = min(handle.when() for handle in loop._scheduled if not handle._cancelled)
        assert timer == pytest.approx(2)  # The ready task's own
        loop.late = 1e-6  # So both run in the same iteration, this one first
        loop.call_at(timer - 1e-9, w.arrive_now)
        await asyncio.sleep(60)
        assert w.count('ready') == 1
        assert w.count('guild_available', 1) == 1


@either_client
@fake_clock
async def test_guild_ready_timeout_of_zero(shards):
    """The guilds come right behind the READY."""
    async with World(1, 2, shards=shards, manual=False, guild_ready_timeout=0) as w:
        await asyncio.sleep(1)
        assert w.count('guild_available', 1) == 1 and w.count('guild_available', 2) == 1 and w.client.is_ready()


@either_client
@fake_clock
async def test_ready_although_requests_fail(shards):
    """The connection breaks as members are requested, then the session is resumed: no new READY comes."""
    async with World(1, 2, 3, shards=shards) as w:
        w.behave(broken=True)
        await w.up(1, 3, members=BIG)
        await asyncio.sleep(1)
        await w.reconnect()
        await w.up(2)
        for request in w.requests():
            await w.answer(request)
        await asyncio.sleep(60)
        assert w.client.is_ready() and w.count('ready') == 1
        for id in (1, 2, 3):
            assert w.count('guild_available', id) == 1
        assert w.client.get_guild(1).get_member(3) and w.client.get_guild(3).get_member(3)
        assert w.state._chunk_requests == {}


@either_client
@fake_clock
async def test_members_arrive_after_a_long_outage(shards):
    """Nearly the same, but the client is ready before the connection is back."""
    async with World(*range(1, 6), shards=shards) as w:
        w.behave(broken=True)
        await w.up(*range(1, 6), members=BIG)
        await asyncio.sleep(600)
        assert w.client.is_ready() and w.count('guild_available', 5) == 1
        await w.reconnect()
        await settle()
        assert len(w.requests()) == 5
        for request in w.requests():
            await w.answer(request)
        assert all(guild.get_member(3) for guild in w.client.guilds)
        await asyncio.sleep(600)
        assert len(w.requests()) == 5 and w.state._chunk_requests == {}


@fake_clock
async def test_joined_guild_whose_request_fails():
    """The bot joins a guild after on_ready, and the member request can't be sent."""
    async with World() as w:
        await w.log_in()
        w.behave(broken=True)
        await w.join(7, BIG)
        await asyncio.sleep(600)
        assert w.count('guild_join', 7) == 1
        await w.reconnect()
        await settle()
        await w.answer(w.requests()[0])
        assert w.client.get_guild(7).get_member(3)


@either_client
@pytest.mark.parametrize('happens', ['unavailable', 'removed'])
@fake_clock
async def test_guild_goes_away_while_it_loads(happens, shards):
    async with World(1, shards=shards) as w:
        await w.up(1, members=BIG)
        await (w.down if happens == 'unavailable' else w.gone)(1)
        await asyncio.sleep(60)
        assert w.count('guild_join', 1) == 0 and w.count('guild_available', 1) == 0


@pytest.mark.parametrize('happens', ['unavailable', 'removed'])
@fake_clock
async def test_guild_goes_away_while_it_loads_after_ready(happens):
    async with World(1) as w:
        await w.log_in()
        w.events.clear()
        await w.down(1)
        await w.up(1, members=BIG)
        await (w.down if happens == 'unavailable' else w.gone)(1)
        await asyncio.sleep(60)
        assert w.count('guild_available', 1) == 0


@fake_clock
async def test_new_session_while_a_guild_loads_after_ready():
    async with World(1) as w:
        await w.log_in()
        w.events.clear()
        await w.down(1)
        await w.up(1, members=HUGE)
        await w.new_session()
        await asyncio.sleep(60)
        assert w.client.get_guild(1).unavailable and w.count('guild_available', 1) == 0


@fake_clock
async def test_joined_guild_is_left_while_it_loads():
    async with World() as w:
        await w.log_in()
        await w.join(7, BIG)
        await w.gone(7)
        await asyncio.sleep(60)
        assert w.count('guild_join', 7) == 0 and w.state._joined_guilds == set()


@either_client
@fake_clock
async def test_guild_joined_before_ready(shards):
    async with World(1, shards=shards) as w:
        await w.join(7)
        await asyncio.sleep(10)
        assert w.count('guild_join', 7) == 1 and w.count('guild_available', 7) == 0


@pytest.mark.parametrize('listed', [True, False])
@fake_clock
async def test_only_new_guilds_without_unavailable_are_joined(listed):
    """A guild from READY isn't joined, even if its GUILD_CREATE doesn't have the key. Neither is one that has it."""
    async with World(*[1] if listed else []) as w:
        await (w.join if listed else w.up)(1)
        await asyncio.sleep(10)
        assert w.count('guild_available', 1) == 1 and w.count('guild_join', 1) == 0


@fake_clock
async def test_guild_event_is_from_the_new_session():
    """A guild that is queued as its shard gets a second READY is unavailable again."""
    async with World(1, 2, shards=1) as w:
        w.use_up_rate_limit()
        await w.up(2, members=BIG)  # The ready task waits until it has requested the members
        await w.up(1)
        assert w.count('guild_available', 1) == 0
        await w.new_session()
        await asyncio.sleep(1)
        assert w.client.get_guild(1).unavailable
        assert w.count('guild_available', 1) == 0


@pytest.mark.parametrize(('when', 'members'), [('start-up', 1), ('start-up', HUGE), ('later', HUGE)])
@either_client
@fake_clock
async def test_new_session_before_the_join_is_announced(shards, when, members):
    """READY lists the guild. The bot still joined it, and the event has the Guild object of the new session."""
    async with World(2, shards=shards) as w:
        joined = []

        async def on_guild_join(guild):
            joined.append(guild)

        w.client.on_guild_join = on_guild_join
        if when == 'later':
            await w.log_in()
        elif members == 1:
            w.use_up_rate_limit()
            await w.up(2, members=BIG)  # The ready task waits until it has requested the members
        await w.join(7, members)
        await w.new_session()
        await asyncio.sleep(1)
        assert joined == []
        await w.up(7)
        await asyncio.sleep(10)
        assert len(joined) == 1 and joined[0] is w.client.get_guild(7)
        assert w.count('guild_available', 7) == 0
        await w.down(7)
        await w.up(7)
        assert w.count('guild_join', 7) == 1 and w.count('guild_available', 7) == 1


@either_client
@fake_clock
async def test_new_session_forgets_queued_guilds(shards):
    """The members of a guild that is queued as a second READY comes aren't requested before it's available again."""
    async with World(1, 2, shards=shards) as w:
        w.use_up_rate_limit()
        await w.up(2, members=BIG)  # The ready task waits until it has requested the members
        await w.up(1, members=BIG)
        await w.new_session()
        await asyncio.sleep(1)
        assert w.requests() == []
        await w.up(1, members=BIG)
        assert len(w.requests()) == 1


@fake_clock
async def test_joined_guild_goes_down_while_it_loads():
    async with World() as w:
        await w.log_in()
        await w.join(7, BIG)
        await w.down(7)
        await asyncio.sleep(60)
        assert w.count('guild_join', 7) == 1 and w.count('guild_available', 7) == 0


@fake_clock
async def test_clear_forgets_a_join_that_was_not_announced():
    async with World() as w:
        await w.log_in()
        await w.join(7, BIG)
        await w.reopen()
        await w.log_in()
        assert w.count('guild_join', 7) == 0 and w.count('guild_available', 7) == 1


@fake_clock
async def test_guild_that_a_new_session_does_not_list():
    """The bot is removed from guild 1 while shard 0 is offline. The other shard's guilds stay."""
    async with World(1, 2, OTHER_SHARD, shards=2) as w:
        await w.log_in()
        w.next(login=9)  # The session can't be resumed
        await w.wire(0).abort()
        await w.gone(1)
        await until(lambda: w.seen['connect'] == 3)
        await w.up(2)
        await asyncio.sleep(10)
        assert sorted(guild.id for guild in w.client.guilds) == [2, OTHER_SHARD]
        assert not w.client.get_guild(OTHER_SHARD).unavailable
        assert w.count('guild_remove', 1) == 0


@either_client
@fake_clock
async def test_close_before_ready(shards):
    async with World(1, shards=shards) as w:
        await settle()
        w.events.clear()
        await w.client.close()
        await asyncio.sleep(60)
        assert not w.client.is_ready() and {*w.events} <= {('disconnect',), ('shard_disconnect', 0)}


@pytest.mark.parametrize('shards', [None, 1, 2])
@fake_clock
async def test_no_ready_while_closing(shards):
    """Closing the socket takes a while. The client would become ready in that time."""
    async with World(shards=shards, guild_ready_timeout=8) as w:
        gate = asyncio.Event()
        for shard in range(shards or 1):
            w.behave(shard, close_gate=gate)
        await asyncio.sleep(1)  # Shard 0 got its READY 5 seconds before shard 1
        asyncio.get_running_loop().call_later(10, gate.set)
        await w.client.close()
        assert gate.is_set()
        await asyncio.sleep(60)
        assert w.count('ready') == 0 and not [event for event in w.events if event[0] == 'shard_ready']
        assert not w.client.is_ready()


@either_client
@fake_clock
async def test_not_ready_after_close(shards):
    async with World(1, shards=shards) as w:
        await w.log_in()
        await w.client.close()
        assert not w.client.is_ready()


@pytest.mark.parametrize('available', [True, False])
@fake_clock
async def test_no_guild_event_after_close(available):
    async with World() as w:
        await w.log_in()
        if available:
            await w.up(7, members=BIG)
        else:
            await w.join(7, BIG)
        w.events.clear()
        await w.client.close()
        await asyncio.sleep(60)
        assert {*w.events} <= {('disconnect',)}


@pytest.mark.parametrize('members', [1, BIG])
@fake_clock
async def test_no_guild_event_while_closing(members):
    """A guild arrives before the socket is closed."""
    async with World() as w:
        await w.log_in()
        gate = asyncio.Event()
        w.behave(close_gate=gate)
        closing = asyncio.create_task(w.client.close())
        await settle()
        await w.join(7, members)
        assert w.client.get_guild(7)
        await asyncio.sleep(10)
        gate.set()
        await closing
        assert w.count('guild_join', 7) == 0


@either_client
@fake_clock
async def test_reopened_client_waits_for_its_own_ready(shards):
    """close(), clear() and a new login, before the first ready task would have ended."""
    async with World(1, shards=shards, guild_ready_timeout=10) as w:
        await settle()
        await w.reopen(hold={'READY'})
        await asyncio.sleep(60)
        assert not w.client.is_ready() and w.events == []


@fake_clock
async def test_reopened_client_waits_for_all_shards():
    """Shard 0 once got a second READY after on_ready. That doesn't count for the reopened client."""
    async with World(1, OTHER_SHARD, shards=2) as w:
        await w.log_in()
        await w.new_session(0)
        await w.log_in()
        await w.reopen(hold={'READY'})
        await w.up(OTHER_SHARD)
        await asyncio.sleep(10)
        assert w.count('shard_ready', 1) == 1 and not w.client.is_ready()


@either_client
@fake_clock
async def test_reopened_client_works(shards):
    async with World(1, shards=shards) as w:
        await w.log_in()
        await w.new_session()
        await w.reopen()
        await w.up(1, members=BIG)
        await w.answer(w.requests()[0])
        await asyncio.sleep(10)
        assert w.client.is_ready() and w.count('ready') == 1 and w.count('guild_available', 1) == 1


@pytest.mark.parametrize('event', ['ready', 'guild_available', 'guild_join', 'guild_remove', 'connect'])
@pytest.mark.parametrize('action', ['chunk', 'query', 'close', 'leave'])
@fake_clock
async def test_handlers_that_call_the_library(event, action):
    """The client becomes ready or closes, and every call ends."""
    w = World(1, 2)
    calls = []

    async def leave(id):
        if str(id) in w.gateway.guilds:
            await w.gone(id)

    async def act(guild):
        if action == 'close':
            await w.client.close()
        elif action == 'leave':
            await leave(guild.id)
        elif action == 'chunk':
            await guild.chunk()
        else:
            try:
                await guild.query_members('a')
            except asyncio.TimeoutError:
                pass

    async def handler(*args):
        calls.append(asyncio.current_task())
        await act(args[0] if args else w.client.get_guild(1))

    setattr(w.client, f'on_{event}', handler)

    async def answer_requests():
        answered = 0
        while True:
            await asyncio.sleep(0.5)
            for request in w.requests()[answered:]:
                answered += 1
                if str(request['guild_id']) in w.gateway.guilds:
                    await w.answer(request)

    async with w:
        answers = asyncio.create_task(answer_requests())
        await settle()
        if not w.client.is_closed():
            await w.up(1, members=BIG)
        if not w.client.is_closed():
            await w.join(7, BIG)
        await asyncio.sleep(4)
        if not w.client.is_closed():
            await w.up(2, members=BIG)
        if not w.client.is_closed():
            await w.join(8, BIG)
        await leave(1)
        await asyncio.sleep(60)
        answers.cancel()
        assert calls and all(task.done() and task.exception() is None for task in calls)
        assert w.client.is_closed() == (action == 'close')
        assert w.client.is_ready() != w.client.is_closed()
        assert w.state._chunk_requests == {}


@fake_clock
async def test_three_readies_in_a_row():
    """The second ready task is cancelled as well, although the first one ends after it was created."""
    async with World(1, guild_ready_timeout=8) as w:
        await settle()
        await w.new_session()
        await asyncio.sleep(1.5)
        await w.new_session()
        await asyncio.sleep(3)  # 9.5 s after the second READY and 3 s after the third
        assert w.count('ready') == 0
        await asyncio.sleep(10)
        assert w.count('ready') == 1


async def old_wait_for(awaitable, timeout):
    """asyncio.wait_for as in Python 3.10 and 3.11. It ignores a cancellation if the result is there already."""
    loop = asyncio.get_running_loop()
    waiter = loop.create_future()

    def release(*_):
        if not waiter.done():
            waiter.set_result(None)

    timer = loop.call_later(timeout, release)
    future = asyncio.ensure_future(awaitable)
    future.add_done_callback(release)
    try:
        try:
            await waiter
        except asyncio.CancelledError:
            if future.done():
                return future.result()
            future.cancel()
            raise
        if not future.done():
            future.cancel()
            await asyncio.wait([future])
        if future.cancelled():
            raise asyncio.TimeoutError
        return future.result()
    finally:
        timer.cancel()


@either_client
@pytest.mark.parametrize('phase', ['guilds', 'members'])
@fake_clock
async def test_old_ready_task_stops(shards, phase, monkeypatch):
    """A second READY comes in the same moment as the first one's guild or members."""
    if sys.version_info >= (3, 12):
        monkeypatch.setattr(asyncio, 'wait_for', old_wait_for)
    async with World(1, shards=shards, guild_ready_timeout=8) as w:
        ready = ('ready',) if shards is None else ('shard_ready', 0)
        await settle()
        if phase == 'members':
            await w.up(1, members=HUGE)
            await asyncio.sleep(9)  # The ready task waits for the members, and the READY ends the request
            await w.new_session()
        else:
            # Only the test can bring them that close together. In between, the client logs in
            w.behave(hold={'GUILD_CREATE'})
            await w.up(1)
            (late,) = w.wire().held
            parse_ready = w.state.parsers['READY']

            def parse_both(data):
                w.state.parsers['READY'] = parse_ready
                w.state.parsers['GUILD_CREATE'](late['d'])
                parse_ready(data)

            w.state.parsers['READY'] = parse_both
            await w.new_session()
            assert w.state.parsers['READY'] is parse_ready
        await asyncio.sleep(6)
        await w.up(1)
        await asyncio.sleep(4)
        assert w.count(*ready) == 0  # It comes 8 s after the last guild
        await asyncio.sleep(10)
        assert w.count(*ready) == 1


@pytest.mark.parametrize('cleared', [False, True])
@pytest.mark.parametrize('shards', [None, 1, 2])
@fake_clock
async def test_close_lets_go_of_guilds_that_the_ready_task_did_not_get_to(shards, cleared):
    """The task waits for the members of the first guild, so the others are still in its queue."""
    others = (OTHER_SHARD, OTHER_SHARD + 1) if shards == 2 else ()
    async with World(1, 2, 3, *others, shards=shards) as w:
        for shard in range(shards or 1):
            w.use_up_rate_limit(shard)
        await w.up(1, 2, 3, *others, members=BIG)
        await asyncio.sleep(3)
        assert len(w.client.guilds) == 3 + len(others)
        await w.client.close()
        await w.task
        if cleared:
            w.client.clear()
        else:
            w.state._guilds.clear()
        w.events.clear()
        await settle()
        gc.collect()
        assert [thing for thing in gc.get_objects() if type(thing) is discord.Guild and thing._state is w.state] == []
