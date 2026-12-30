"""How the client becomes ready: READY, the guilds that follow, their events, on_ready, and close() at any moment."""

from __future__ import annotations

import asyncio
import sys

import pytest

from fake_gateway import World, run, scenario, settle

BIG = 300  # Members. The guild is large, so the library asks for them.
OTHER_SHARD = 1 << 22  # A guild of shard 1 if there are two shards.
either_client = pytest.mark.parametrize('shards', [None, 1])  # Client and AutoShardedClient


@scenario
async def test_other_shards_go_on_when_one_starts_over():
    """Shard 0 gets a second READY while shard 1 still loads."""
    async with World(shards=2) as w:
        await w.ready(1, shard=0)
        await w.ready(OTHER_SHARD, shard=1)
        await settle()
        await w.ready(1, shard=0)
        await w.guild_create(1, members=1, shard=0)
        await w.guild_create(OTHER_SHARD, members=1, shard=1)
        await asyncio.sleep(60)
        assert w.client.is_ready() and w.count('ready') == 1
        assert w.count('shard_ready', 0) == 1 and w.count('shard_ready', 1) == 1
        assert w.count('guild_available', OTHER_SHARD) == 1


@either_client
@scenario
async def test_guild_arrives_while_another_one_loads(shards):
    async with World(shards=shards) as w:
        await w.ready(1, 2)
        await w.guild_create(1, members=BIG)
        await asyncio.sleep(3)  # After 2 s without a guild, the ready task only waits for the members.
        await w.guild_create(2, members=1)
        assert w.count('guild_available', 2) == 1
        await w.answer(w.requests()[0])
        await asyncio.sleep(60)
        assert w.count('ready') == 1
        assert w.count('guild_available', 1) == 1 and w.count('guild_available', 2) == 1


def _step(coro):
    with pytest.raises(StopIteration):
        coro.send(None)


@either_client
@scenario
async def test_guild_arrives_as_the_timer_fires(shards):
    """In the iteration of the event loop in which the 2 seconds are over."""
    async with World(shards=shards) as w:
        await w.ready(1)
        await settle()
        loop = asyncio.get_running_loop()
        # This runs just before the ready task's own timer
        timer = min(handle.when() for handle in loop._scheduled if not handle._cancelled)
        loop.call_at(timer - 1e-9, _step, w.guild_create(1, members=1))
        await asyncio.sleep(60)
        assert w.count('ready') == 1
        assert w.count('guild_available', 1) == 1


@either_client
@scenario
async def test_guild_ready_timeout_of_zero(shards):
    async with World(shards=shards, guild_ready_timeout=0) as w:
        await w.ready(1, 2)
        await w.guild_create(1, members=1)
        await w.guild_create(2, members=1)
        await asyncio.sleep(1)
        assert w.count('guild_available', 1) == 1 and w.count('guild_available', 2) == 1 and w.client.is_ready()


@either_client
@scenario
async def test_ready_although_requests_fail(shards):
    """The connection breaks as members are requested, then the session is resumed: no new READY comes."""
    async with World(shards=shards) as w:
        await w.ready(1, 2, 3)
        await settle()
        w.ws[0].socket.broken = True
        await w.guild_create(1, members=BIG)
        await w.guild_create(3, members=BIG)
        await asyncio.sleep(1)
        w.connect()
        await w.resumed()
        await w.guild_create(2, members=1)
        await settle()
        for request in w.requests():
            await w.answer(request)
        await asyncio.sleep(60)
        assert w.client.is_ready() and w.count('ready') == 1
        for guild in (1, 2, 3):
            assert w.count('guild_available', guild) == 1
        assert w.client.get_guild(1).get_member(3) and w.client.get_guild(3).get_member(3)
        assert w.state._chunk_requests == {}


@either_client
@scenario
async def test_members_arrive_after_a_long_outage(shards):
    """Nearly the same, but the client is ready before the connection is back."""
    async with World(shards=shards) as w:
        await w.ready(*range(1, 6))
        await settle()
        w.ws[0].socket.broken = True
        for guild in range(1, 6):
            await w.guild_create(guild, members=BIG)
        await asyncio.sleep(600)
        assert w.client.is_ready() and w.count('guild_available', 5) == 1
        w.connect()
        await w.resumed()
        await settle()
        assert len(w.requests()) == 5
        for request in w.requests():
            await w.answer(request)
        assert all(guild.get_member(3) for guild in w.client.guilds)
        await asyncio.sleep(600)
        assert len(w.requests()) == 5 and w.state._chunk_requests == {}


@scenario
async def test_joined_guild_whose_request_fails():
    """The bot joins a guild after on_ready, and the member request can't be sent."""
    async with World() as w:
        await w.log_in()
        w.ws[0].socket.broken = True
        await w.guild_create(7, members=BIG, available=False)
        await asyncio.sleep(600)
        assert w.count('guild_join', 7) == 1
        w.connect()
        await w.resumed()
        await settle()
        await w.answer(w.requests()[0])
        assert w.client.get_guild(7).get_member(3)


@either_client
@pytest.mark.parametrize('happens', ['unavailable', 'removed'])
@scenario
async def test_guild_goes_away_while_it_loads(happens, shards):
    async with World(shards=shards) as w:
        await w.ready(1)
        await w.guild_create(1, members=BIG)
        await settle()
        await (w.guild_down if happens == 'unavailable' else w.guild_gone)(1)
        await asyncio.sleep(60)
        assert w.count('guild_join', 1) == 0 and w.count('guild_available', 1) == 0


@pytest.mark.parametrize('happens', ['unavailable', 'removed'])
@scenario
async def test_guild_goes_away_while_it_loads_after_ready(happens):
    async with World() as w:
        await w.log_in(1)
        w.events.clear()
        await w.guild_down(1)
        await w.guild_create(1, members=BIG)
        await settle()
        await (w.guild_down if happens == 'unavailable' else w.guild_gone)(1)
        await asyncio.sleep(60)
        assert w.count('guild_available', 1) == 0


@scenario
async def test_new_session_while_a_guild_loads_after_ready():
    async with World() as w:
        await w.log_in(1)
        w.events.clear()
        await w.guild_down(1)
        await w.guild_create(1, members=BIG)
        await settle()
        await w.ready(1)
        await asyncio.sleep(60)
        assert w.client.get_guild(1).unavailable and w.count('guild_available', 1) == 0


@scenario
async def test_joined_guild_is_left_while_it_loads():
    async with World() as w:
        await w.log_in()
        await w.guild_create(7, members=BIG, available=False)
        await settle()
        await w.guild_gone(7)
        await asyncio.sleep(60)
        assert w.count('guild_join', 7) == 0 and w.state._joined_guilds == set()


@either_client
@scenario
async def test_guild_joined_before_ready(shards):
    async with World(shards=shards) as w:
        await w.ready(1)
        await w.guild_create(7, members=1, available=False)
        await asyncio.sleep(10)
        assert w.count('guild_join', 7) == 1 and w.count('guild_available', 7) == 0


@pytest.mark.parametrize('listed', [True, False])
@scenario
async def test_only_new_guilds_without_unavailable_are_joined(listed):
    """A guild from READY isn't joined, even if its GUILD_CREATE doesn't have the key. Neither is one that has it."""
    async with World() as w:
        await w.log_in()
        if listed:
            await w.ready(1)
        await w.guild_create(1, members=1, available=not listed)
        await asyncio.sleep(10)
        assert w.count('guild_available', 1) == 1 and w.count('guild_join', 1) == 0


@scenario
async def test_guild_event_is_from_the_new_session():
    """A guild that is queued as its shard gets a second READY is unavailable again."""
    async with World(shards=1) as w:
        await w.ready(1)
        await settle()
        await w.guild_create(1, members=1)
        await w.ready(1)  # Right behind it in the socket's buffer
        await asyncio.sleep(1)
        assert w.client.get_guild(1).unavailable
        assert w.count('guild_available', 1) == 0


@pytest.mark.parametrize(('when', 'members'), [('start-up', 1), ('start-up', BIG), ('later', BIG)])
@either_client
@scenario
async def test_new_session_before_the_join_is_announced(shards, when, members):
    """READY lists the guild. The bot still joined it, and the event has the Guild object of the new session."""
    async with World(shards=shards) as w:
        joined = []

        async def on_guild_join(guild):
            joined.append(guild)

        w.client.on_guild_join = on_guild_join
        await (w.ready() if when == 'start-up' else w.log_in())
        await settle()
        await w.guild_create(7, members=members, available=False)
        await w.ready(7)
        await asyncio.sleep(1)
        assert joined == []
        await w.guild_create(7, members=1)
        await asyncio.sleep(10)
        assert len(joined) == 1 and joined[0] is w.client.get_guild(7)
        assert w.count('guild_available', 7) == 0
        await w.guild_down(7)
        await w.guild_create(7, members=1)
        assert w.count('guild_join', 7) == 1 and w.count('guild_available', 7) == 1


@either_client
@scenario
async def test_new_session_forgets_queued_guilds(shards):
    """The members of a guild that is queued as a second READY comes aren't requested before it's available again."""
    async with World(shards=shards) as w:
        await w.ready(1)
        await settle()
        await w.guild_create(1, members=BIG)
        await w.ready(1)
        await asyncio.sleep(1)
        assert w.requests() == []
        await w.guild_create(1, members=BIG)
        await settle()
        assert len(w.requests()) == 1


@scenario
async def test_joined_guild_goes_down_while_it_loads():
    async with World() as w:
        await w.log_in()
        await w.guild_create(7, members=BIG, available=False)
        await settle()
        await w.guild_down(7)
        await asyncio.sleep(60)
        assert w.count('guild_join', 7) == 1 and w.count('guild_available', 7) == 0


@scenario
async def test_clear_forgets_a_join_that_was_not_announced():
    async with World() as w:
        await w.log_in()
        await w.guild_create(7, members=BIG, available=False)
        await w.reopen()
        await w.log_in(7)
        assert w.count('guild_join', 7) == 0 and w.count('guild_available', 7) == 1


@scenario
async def test_guild_that_a_new_session_does_not_list():
    """The bot is removed from guild 1 while shard 0 is offline. The other shard's guilds stay."""
    async with World(shards=2) as w:
        await w.ready(1, 2, shard=0)
        await w.log_in(OTHER_SHARD, shard=1)
        w.connect(0)
        await w.log_in(2, shard=0)
        assert sorted(guild.id for guild in w.client.guilds) == [2, OTHER_SHARD]
        assert not w.client.get_guild(OTHER_SHARD).unavailable


@either_client
@scenario
async def test_close_before_ready(shards):
    async with World(shards=shards) as w:
        await w.ready(1)
        await settle()
        await w.client.close()
        w.events.clear()
        await asyncio.sleep(60)
        assert not w.client.is_ready() and w.events == []


@pytest.mark.parametrize('shards', [None, 1, 2])
@scenario
async def test_no_ready_while_closing(shards):
    """Closing the socket takes a second. The client would become ready in that time."""
    async with World(shards=shards) as w:
        for shard in range(shards or 1):
            await w.ready(shard=shard)
            w.ws[shard].socket.close_takes = 1
        await asyncio.sleep(1.5)
        await w.client.close()
        await asyncio.sleep(60)
        assert w.count('ready') == 0 and not [event for event in w.events if event[0] == 'shard_ready']
        assert not w.client.is_ready()


@either_client
@scenario
async def test_not_ready_after_close(shards):
    async with World(shards=shards) as w:
        await w.log_in(1)
        assert w.client.is_ready()
        await w.client.close()
        assert not w.client.is_ready()


@pytest.mark.parametrize('available', [True, False])
@scenario
async def test_no_guild_event_after_close(available):
    async with World() as w:
        await w.log_in()
        await w.guild_create(7, members=BIG, available=available)
        await settle()
        await w.client.close()
        w.events.clear()
        await asyncio.sleep(60)
        assert w.events == []


@pytest.mark.parametrize('members', [1, BIG])
@scenario
async def test_no_guild_event_while_closing(members):
    """A guild arrives before the socket is closed."""
    async with World() as w:
        await w.log_in()
        w.ws[0].socket.close_takes = 10
        closing = asyncio.create_task(w.client.close())
        await settle()
        await w.guild_create(7, members=members, available=False)
        await closing
        assert w.count('guild_join', 7) == 0


@either_client
@scenario
async def test_reopened_client_waits_for_its_own_ready(shards):
    """close(), clear() and a new login within 2 seconds."""
    async with World(shards=shards) as w:
        await w.ready(1)
        await settle()
        await w.reopen()
        await asyncio.sleep(60)
        assert not w.client.is_ready()


@scenario
async def test_reopened_client_waits_for_all_shards():
    """Shard 0 once got a second READY after on_ready. That doesn't count for the reopened client."""
    async with World(shards=2) as w:
        await w.ready(1, shard=0)
        await w.log_in(OTHER_SHARD, shard=1)
        await w.log_in(1, shard=0)
        await w.reopen()
        await w.log_in(OTHER_SHARD, shard=1)
        assert not w.client.is_ready()


@either_client
@scenario
async def test_reopened_client_works(shards):
    async with World(shards=shards) as w:
        await w.log_in(1)
        await w.ready(1)
        await settle()
        await w.reopen()
        await w.ready(1)
        await w.guild_create(1, members=BIG)
        await settle()
        await w.answer(w.requests()[0])
        await asyncio.sleep(10)
        assert w.client.is_ready() and w.count('ready') == 1 and w.count('guild_available', 1) == 1


@pytest.mark.parametrize('event', ['ready', 'guild_available', 'guild_join', 'guild_remove', 'connect'])
@pytest.mark.parametrize('action', ['chunk', 'query', 'close', 'leave'])
def test_handlers_that_call_the_library(event, action):
    """The client becomes ready or closes, and every call ends."""

    async def main():
        async with World() as w:
            calls = []

            async def act(guild):
                if action == 'close':
                    await w.client.close()
                elif action == 'leave':
                    if w.client.get_guild(guild.id):
                        await w.guild_gone(guild.id)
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

            async def discord():
                answered = 0
                while True:
                    await asyncio.sleep(0.5)
                    for request in w.requests()[answered:]:
                        answered += 1
                        await w.answer(request)

            answers = asyncio.create_task(discord())
            await w.ready(1, 2)
            await settle()
            await w.guild_create(1, members=BIG)
            if not w.client.is_closed():
                await w.guild_create(7, members=BIG, available=False)
            await asyncio.sleep(4)
            if not w.client.is_closed():
                await w.guild_create(2, members=BIG)
                await w.guild_create(8, members=BIG, available=False)
                await w.guild_gone(1)
            await asyncio.sleep(60)
            answers.cancel()
            assert calls and all(task.done() and task.exception() is None for task in calls)
            assert w.client.is_closed() == (action == 'close')
            assert w.client.is_ready() != w.client.is_closed()
            assert w.state._chunk_requests == {}

    # A handler can't be started once close() has removed the client's loop
    assert [message for message in run(main()) if 'create_task' not in message] == []


@scenario
async def test_three_readies_in_a_row():
    """The second ready task is cancelled as well, although the first one ends after it was created."""
    async with World() as w:
        await w.ready(1)
        await settle()
        await w.ready(1)
        await asyncio.sleep(1.5)
        await w.ready(1)
        await asyncio.sleep(1)  # 2.5 s after the second READY and 1 s after the third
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
def test_old_ready_task_stops(shards, phase, monkeypatch):
    """A second READY comes in the same moment as the first one's guild or members."""
    if sys.version_info >= (3, 12):
        monkeypatch.setattr(asyncio, 'wait_for', old_wait_for)

    async def main():
        async with World(shards=shards) as w:
            ready = ('ready',) if shards is None else ('shard_ready', 0)
            await w.ready(1)
            await settle()
            await w.guild_create(1, members=BIG if phase == 'members' else 1)
            if phase == 'members':
                await asyncio.sleep(3)
            await w.ready(1)
            await asyncio.sleep(1.5)
            await w.guild_create(1, members=1)
            await asyncio.sleep(1)
            assert w.count(*ready) == 0  # It comes 2 s after the last guild
            await asyncio.sleep(10)
            assert w.count(*ready) == 1

    assert run(main()) == []
