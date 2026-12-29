"""One test per bug in ../README.md. Each states the correct behavior and fails on the current library code.

`xfail(strict=True)` makes the run fail if a bug stops reproducing. Remove the marker when the bug is fixed.
"""

import asyncio
import sys

import pytest

from world import World, finishes, run, settle

bug = pytest.mark.xfail(strict=True, raises=AssertionError)
BIG = 300


async def ready_client(w, *guilds, shard=0):
    """Logs in with small guilds that need no chunking, and waits for on_ready."""
    await w.ready(*guilds, shard=shard)
    for guild in guilds:
        await w.guild_create(guild, members=1, shard=shard)
    await asyncio.sleep(10)


def scenario(coro_function):
    def test():
        run(coro_function())

    test.__name__ = coro_function.__name__
    test.__doc__ = coro_function.__doc__
    return test


# The ready task


@bug
@scenario
async def test_task_ref():
    """Three READYs in a row. The first task, cancelled, forgets the second, so the third can't cancel it."""
    async with World() as w:
        await w.ready(1)
        await settle()
        await w.ready(1)
        await settle()  # The first task's `finally` runs here.
        assert w.state._ready_task is not None


@bug
@scenario
async def test_task_ref_effect():
    """What test_task_ref leads to: on_ready fires twice, the first time before the guild has arrived."""
    async with World() as w:
        await w.ready(1)
        await settle()
        await w.ready(1)
        await settle()
        await asyncio.sleep(1.5)
        await w.ready(1)
        await asyncio.sleep(1)  # 2.5 s after the second READY and 1 s after the third.
        assert w.count('ready') == 0


@bug
@scenario
async def test_gather_cancel():
    """Shard 0 gets a second READY while shard 1 still loads. Shard 1's guild events must still arrive."""
    async with World(shards=2) as w:
        other = 1 << 22  # A guild on shard 1.
        await w.ready(1, shard=0)
        await w.ready(other, shard=1)
        await settle()
        await w.ready(1, shard=0)
        await w.guild_create(1, members=1, shard=0)
        await w.guild_create(other, members=1, shard=1)
        await asyncio.sleep(60)
        assert w.client.is_ready()
        assert w.count('shard_ready', 1) == 1 and w.count('guild_available', other) == 1


@bug
@pytest.mark.skipif(sys.version_info >= (3, 12), reason='wait_for only swallows cancellations before Python 3.12')
@pytest.mark.parametrize('shards', [None, 1])
@pytest.mark.parametrize('phase', ['guilds', 'members'])
def test_swallowed_cancel(shards, phase):
    """A second READY while the first one's guilds or members arrive. The old ready task goes on."""

    async def main():
        async with World(shards=shards) as w:
            await w.ready(1)
            await settle()
            await w.guild_create(1, members=BIG if phase == 'members' else 1)
            await asyncio.sleep(3 if phase == 'members' else 0)
            await w.ready(1)
            await asyncio.sleep(1.5)
            await w.guild_create(1, members=1)
            assert w.count('ready') == 0
            await asyncio.sleep(1)
            assert w.count('ready') == 0  # 2 s after the last guild at the earliest.
            await asyncio.sleep(10)
            assert w.count('ready') == 1

    run(main())


@bug
@scenario
async def test_old_queue():
    """A guild queued before a shard's second READY must not be announced from the old session."""
    async with World(shards=1) as w:
        await w.ready(1)
        await settle()
        await w.guild_create(1, members=1)
        await w.ready(1)  # Right behind it in the socket's buffer. Guild 1 is unavailable again.
        await asyncio.sleep(1)
        assert w.state._get_guild(1).unavailable
        assert w.count('guild_available', 1) == 0


@bug
@scenario
async def test_late_guild():
    """A guild arrives while the ready task waits for another guild's members."""
    async with World() as w:
        await w.ready(1, 2)
        await w.guild_create(1, members=BIG)
        await asyncio.sleep(3)  # 2 s without a GUILD_CREATE ends the first phase.
        await w.guild_create(2, members=1)
        await w.answer(w.requests()[0])
        await asyncio.sleep(60)
        assert w.count('ready') == 1
        assert w.count('guild_available', 2) == 1


@pytest.mark.xfail(sys.version_info >= (3, 12), reason='bug', strict=True, raises=AssertionError)
@scenario
async def test_late_guild_same_tick():
    """A guild arrives in the same loop iteration in which the 2 second timer fires. Only since Python 3.12."""
    async with World() as w:
        await w.ready(1)
        await settle()
        loop = asyncio.get_running_loop()
        # Runs just before the ready task's own timer, in the same iteration.
        timer = min((h for h in loop._scheduled if not h._cancelled and h.when() < 10), key=lambda h: h.when())
        create = w.guild_create(1, members=1)
        loop.call_at(timer.when() - 1e-9, lambda: _drive(create))
        await asyncio.sleep(60)
        assert w.count('ready') == 1
        assert w.count('guild_available', 1) == 1


def _drive(coro):
    try:
        coro.send(None)
    except StopIteration:
        pass
    else:
        raise RuntimeError('expected no suspension')


@bug
@pytest.mark.parametrize('shards', [None, 1])
def test_send_kills_ready(shards):
    """The connection breaks as members are requested, then the session is resumed: no new READY comes."""

    async def main():
        async with World(shards=shards) as w:
            await w.ready(1, 2)
            await settle()
            w.ws[0].socket.broken = True
            await w.guild_create(1, members=BIG)
            await settle()
            w.connect()
            await w.event('RESUMED', {})
            await w.guild_create(2, members=1)
            await asyncio.sleep(600)
            assert w.count('guild_available', 2) == 1
            assert w.client.is_ready()

    run(main())


@bug
@scenario
async def test_send_kills_event():
    """Same broken connection, for a guild the bot joins after on_ready."""
    async with World() as w:
        await ready_client(w)
        w.ws[0].socket.broken = True
        await w.guild_create(7, members=BIG, available=False)
        await asyncio.sleep(600)
        assert w.count('guild_join', 7) == 1


@bug
@pytest.mark.parametrize('happens', ['unavailable', 'removed', 'joined'])
def test_wrong_event(happens):
    """What the ready task announces about a guild must be true."""

    async def main():
        async with World() as w:
            await w.ready(1)
            if happens == 'joined':
                await w.guild_create(7, members=1, available=False)
                await asyncio.sleep(10)
                assert w.count('guild_join', 7) == 1
                return
            await w.guild_create(1, members=BIG)
            await settle()
            await (w.guild_down if happens == 'unavailable' else w.guild_gone)(1)
            await asyncio.sleep(60)
            assert w.count('guild_join', 1) == 0 and w.count('guild_available', 1) == 0

    run(main())


@bug
@pytest.mark.parametrize('happens', ['unavailable', 'removed'])
def test_wrong_event_after_ready(happens):
    """The same for `_chunk_and_dispatch`."""

    async def main():
        async with World() as w:
            await ready_client(w, 1)
            w.events.clear()
            await w.guild_down(1)
            await w.guild_create(1, members=BIG)
            await settle()
            await (w.guild_down if happens == 'unavailable' else w.guild_gone)(1)
            await asyncio.sleep(60)
            assert w.count('guild_available', 1) == 0

    run(main())


@bug
@scenario
async def test_phantom():
    """The bot is removed from guild 1 while shard 0 is offline. READY no longer lists it."""
    async with World(shards=1) as w:
        await ready_client(w, 1, 2)
        w.connect()
        await ready_client(w, 2)
        assert [g.id for g in w.client.guilds] == [2]


# Member requests


@bug
@scenario
async def test_shard_clear():
    """A shard gets a new session after on_ready. The old session's request can't be answered any more."""
    async with World(shards=1) as w:
        await ready_client(w, 1)
        task = asyncio.create_task(w.client.get_guild(1).chunk())
        await settle()
        assert len(w.requests()) == 1
        w.connect()
        await w.ready(1)
        await w.guild_create(1, members=BIG)
        await settle()
        assert len(w.requests()) == 1, 'the new session was never asked for the members'


@bug
@scenario
async def test_shard_clear_hang():
    """The caller in test_shard_clear waits forever."""
    async with World(shards=1) as w:
        await ready_client(w, 1)
        task = asyncio.create_task(w.client.get_guild(1).chunk())
        await settle()
        w.connect()
        await ready_client(w, 1)
        assert await finishes(task)


@bug
@scenario
async def test_owned_send_error():
    """The first caller's send fails. A later call, on a healthy connection, must send again."""
    async with World() as w:
        await ready_client(w, 1)
        guild = w.client.get_guild(1)
        w.ws[0].socket.broken = True
        first = asyncio.create_task(guild.chunk())
        assert await finishes(first) and isinstance(first.exception(), ConnectionResetError)
        w.connect()
        await w.event('RESUMED', {})
        second = asyncio.create_task(guild.chunk())
        await settle()
        assert len(w.requests()) == 1


@bug
@scenario
async def test_owned_send_cancel():
    """The first caller gives up while the rate limiter holds its send. The second caller still waits."""
    async with World() as w:
        await ready_client(w, 1)
        guild = w.client.get_guild(1)
        w.use_up_rate_limit()
        first = asyncio.create_task(asyncio.wait_for(guild.chunk(), 5))
        await settle()
        second = asyncio.create_task(guild.chunk())
        await asyncio.sleep(120)
        assert isinstance(first.exception(), asyncio.TimeoutError)
        assert len(w.requests()) == 1


@bug
@pytest.mark.parametrize('kind', ['chunk', 'query'])
def test_lost_wakeup(kind):
    """A READY clears a request while the rate limiter holds its send. The caller waits after that."""

    async def main():
        async with World() as w:
            await ready_client(w, 1)
            guild = w.client.get_guild(1)
            w.use_up_rate_limit()
            task = asyncio.create_task(guild.chunk() if kind == 'chunk' else guild.query_members('a'))
            await settle()
            await ready_client(w, 1)
            assert w.state._chunk_requests == {}
            await asyncio.sleep(60 - 10 + 29)  # The send is let go after 60 s. query_members then waits 30 s.
            assert task.done()

    run(main())


@bug
@pytest.mark.parametrize('kind', ['chunk', 'query'])
def test_lost_wakeup_answer(kind):
    """The answer arrives before `send_str` returns, because the socket's write buffer is full."""

    async def main():
        async with World() as w:
            await ready_client(w, 1)
            guild = w.client.get_guild(1)

            async def slow_drain(message):
                await asyncio.sleep(1)

            w.ws[0].socket.on_send = slow_drain
            task = asyncio.create_task(guild.chunk() if kind == 'chunk' else guild.query_members('a'))
            await settle()
            await w.answer(w.requests()[0])
            await asyncio.sleep(10)
            assert task.done()

    run(main())


@bug
@scenario
async def test_no_answer():
    """The request goes into a dead connection. The session is resumed, so there's no READY to clear it."""
    async with World() as w:
        await ready_client(w, 1)
        w.ws[0].socket.blackhole = True
        task = asyncio.create_task(w.client.get_guild(1).chunk())
        await settle()
        w.connect()
        await w.event('RESUMED', {})
        await asyncio.sleep(31)
        assert len(w.requests()) == 1, 'the members were not requested again'
        await w.answer(w.requests()[0])
        assert await finishes(task) and len(task.result()) == 3


@bug
@scenario
async def test_no_answer_rate_limited():
    """Discord refuses the request with a RATE_LIMITED event, which the library doesn't know."""
    async with World() as w:
        await ready_client(w, 1)
        task = asyncio.create_task(w.client.get_guild(1).chunk())
        await settle()
        await w.rate_limited(w.requests()[0], 20.5)
        await asyncio.sleep(20.4)
        assert len(w.requests()) == 1
        await asyncio.sleep(0.2)
        assert len(w.requests()) == 2, 'the members were not requested again'
        await w.answer(w.requests()[1])
        assert await finishes(task)


@bug
@scenario
async def test_no_answer_restarted_bot():
    """A bot that restarts within 30 s is refused the members of every guild. It never gets them."""
    async with World() as w:
        await w.ready(1)
        await w.guild_create(1, members=BIG)
        await settle()
        await w.rate_limited(w.requests()[0], 25)
        await asyncio.sleep(60)
        assert w.client.is_ready()
        assert len(w.requests()) == 2


@bug
@scenario
async def test_no_answer_outage():
    """The guild goes down before it answers. When it's back, nobody asks for its members again."""
    async with World() as w:
        await ready_client(w, 1)
        asyncio.create_task(w.client.get_guild(1).chunk())
        await settle()
        await w.guild_down(1)
        await asyncio.sleep(600)
        await w.guild_create(1, members=BIG)
        await asyncio.sleep(60)
        assert len(w.requests()) == 2


@bug
@scenario
async def test_evicted():
    """The bot is removed from the guild while chunk() waits."""
    async with World() as w:
        await ready_client(w, 1)
        task = asyncio.create_task(w.client.get_guild(1).chunk())
        await settle()
        await w.guild_gone(1)
        await w.answer(w.requests()[0])  # Even an answer doesn't help: it's dropped.
        assert await finishes(task)


@bug
@scenario
async def test_query_leak():
    """query_members gives up after 30 s, but its request stays registered."""
    async with World() as w:
        await ready_client(w, 1)
        for _ in range(3):
            with pytest.raises(asyncio.TimeoutError):
                await w.client.get_guild(1).query_members('a')
        assert len(w.state._chunk_requests) == 0


@bug
@scenario
async def test_cache_ignored():
    """chunk(cache=True) joins a request that was started with cache=False."""
    import discord

    async with World(member_cache_flags=discord.MemberCacheFlags.none(), chunk_guilds_at_startup=False) as w:
        await ready_client(w, 1)
        guild = w.client.get_guild(1)
        first = asyncio.create_task(guild.chunk(cache=False))
        await settle()
        second = asyncio.create_task(guild.chunk(cache=True))
        await settle()
        await w.answer(w.requests()[0])
        await asyncio.gather(first, second)
        assert guild.get_member(2) is not None


# Closing


@bug
@pytest.mark.parametrize('shards', [None, 1])
def test_closing_ready(shards):
    """close() while the ready task is still waiting."""

    async def main():
        async with World(shards=shards) as w:
            await w.ready(1)
            await settle()
            await w.client.close()
            w.events.clear()
            await asyncio.sleep(60)
            assert not w.client.is_ready() and w.count('ready') == 0

    run(main())


@bug
@scenario
async def test_closing_sharded_is_ready():
    """is_ready() is False after Client.close(), but stays True after AutoShardedClient.close()."""
    async with World(shards=1) as w:
        await ready_client(w, 1)
        await w.client.close()
        assert not w.client.is_ready()


@bug
@scenario
async def test_closing_chunk():
    """close() while chunk() waits. No answer can come any more."""
    async with World() as w:
        await ready_client(w, 1)
        task = asyncio.create_task(w.client.get_guild(1).chunk())
        await settle()
        await w.client.close()
        assert await finishes(task)


@bug
@pytest.mark.parametrize('shards', [None, 1])
def test_closing_reopened(shards):
    """close(), clear() and a new login within 2 seconds. The old ready task makes the new opening ready."""

    async def main():
        async with World(shards=shards) as w:
            await w.ready(1)
            await settle()
            await w.reopen()
            await asyncio.sleep(60)
            assert not w.client.is_ready()

    run(main())


@bug
@scenario
async def test_closing_reopened_shards():
    """Shard 0 once got a second READY, so its old task is still in `_ready_tasks` after close() and clear()."""
    async with World(shards=2) as w:
        other = 1 << 22  # A guild on shard 1.
        await w.ready(1, shard=0)
        await w.ready(other, shard=1)
        await asyncio.sleep(10)
        await w.ready(1, shard=0)
        await asyncio.sleep(10)
        await w.reopen()
        await w.ready(other, shard=1)
        await asyncio.sleep(10)
        assert not w.client.is_ready(), 'ready, although shard 0 has not logged in'


@bug
@scenario
async def test_closing_event():
    """close() while a joined guild's members load. The event comes seconds after close() returned."""
    async with World() as w:
        await ready_client(w)
        await w.guild_create(7, members=BIG, available=False)
        await settle()
        await w.client.close()
        w.events.clear()
        await asyncio.sleep(60)
        assert w.events == []
