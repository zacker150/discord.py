"""A cleanup changes the presence while the bot closes, and the connection is lost. close() waits for the cleanup.

See ClosingEnds in specs/gateway-limiter/PresenceLimiter.tla.
"""

from __future__ import annotations

import asyncio
import random

import pytest

import discord
from discord.ext import commands
from fakes.clock import fake_clock, settle
from state_world import World, finishes
from test_presence_limit import OTHER, assert_shown, both_clients, change, fill, now, seen

places = pytest.mark.parametrize('where', ['cog', 'translator'])
ctrl_c = pytest.mark.parametrize('interrupted', [False, True])


async def add_cleanup(w, where, run):
    """Bot.close() unloads cogs before the client counts as closed, and the translator after that."""

    class Cog(commands.Cog):
        async def cog_unload(self):
            await run()

    class Translator(discord.app_commands.Translator):
        async def unload(self):
            await run()

        async def translate(self, string, locale, context):
            return None

    if where == 'cog':
        await w.client.add_cog(Cog())
    else:
        await w.client._connection.set_translator(Translator())


class Goodbye:
    """A last presence. Use it as a cleanup."""

    def __init__(self, w, **options):
        self.w, self.options = w, options
        self.start = self.end = self.error = None

    async def __call__(self):
        self.start = now()
        try:
            await self.w.client.change_presence(activity=discord.Game('bye'), **self.options)
        except ConnectionResetError as error:
            self.error = error
        self.end = now()

    @property
    def waits(self):
        return self.start is not None and self.end is None


async def closing_bot(w, where, interrupted=False):
    """It closes, and its cleanup waits for room."""
    await w.log_in()
    bye = Goodbye(w)
    await add_cleanup(w, where, bye)
    await fill(w)
    if interrupted:
        await interrupt(w)
    closing = asyncio.create_task(w.client.close())
    await asyncio.sleep(1)
    assert bye.waits and not closing.done()
    return bye, closing


async def interrupt(w):
    """Ctrl+C. asyncio.run() cancels start(), and the bot is closed after that."""
    w.task.cancel()
    await settle()


async def lose(w, how='aborted', shard=0, wire=None):
    wire = wire or w.wire(shard)
    if how == 'aborted':
        await wire.abort()
    elif how == 'closed':
        wire.conn.close(4000)
    elif how == 'timed out':
        wire.conn.close(4009)  # The session is over, too
    elif how == 'asked to reconnect':
        wire.conn.signal(7)
    elif how == 'session ended':
        wire.conn.signal(9, False)
    await w.flush()
    await settle()


async def release(w):
    """Discord goes on with what it has held, if it has."""
    for wire in w.server.wires:
        if wire.held and not wire.closed:
            await wire.release()


async def closes(w, closing, seconds=100):
    """close() ends, also a second one, and the bot can be started again."""
    again = asyncio.create_task(w.client.close())
    assert await finishes(closing, seconds), 'close() never ends'
    assert await finishes(again, 1)
    w.pause = 0.0
    if not await finishes(w.task, 300):
        await w.server.wires[-1].abort()  # The fake still talks to a client that has closed its HTTP session
    try:
        await w.task
    except (asyncio.CancelledError, discord.DiscordException):
        w.task = asyncio.create_task(asyncio.sleep(0))  # For reopen()
    await w.reopen()
    await w.log_in()
    await w.client.change_presence(activity=discord.Game('again'))
    assert_shown(w, 'again')
    await fill(w, 4)
    sixth = await change(w, 'sixth')
    await lose(w)  # Somebody connects again in this opening, so it goes on waiting
    assert not sixth.done()
    await sixth
    assert_shown(w, 'sixth')


@both_clients
@places
@ctrl_c
@fake_clock
async def test_last_presence_of_a_cleanup_is_sent(shards, where, interrupted):
    """It waits for room as long as there is a connection."""
    async with World(1, shards=shards, bot=True) as w:
        bye, closing = await closing_bot(w, where, interrupted)
        wire = w.wire()
        await closing
        assert bye.error is None and bye.end - bye.start == 20.5
        assert wire.conn.data(3)[-1]['activities'][0]['name'] == 'bye'


@both_clients
@places
@ctrl_c
@fake_clock
async def test_cleanup_waits_for_earlier_calls(shards, where, interrupted):
    """The connection is still there, so they wait for room as before."""
    async with World(1, shards=shards, bot=True) as w:
        await w.log_in()
        await fill(w)
        calls = [await change(w, i) for i in range(3)]
        await add_cleanup(w, where, lambda: asyncio.wait(calls))
        if interrupted:
            await interrupt(w)
        wire, start = w.wire(), now()
        await w.client.close()
        assert [c.exception() for c in calls] == [None] * 3 and now() - start == 20.5
        assert wire.conn.data(3)[-1]['activities'][0]['name'] == '2'


@both_clients
@places
@ctrl_c
@pytest.mark.parametrize('how', ['aborted', 'closed', 'asked to reconnect', 'session ended'])
@fake_clock
async def test_connection_is_lost_while_a_cleanup_waits(shards, where, interrupted, how):
    async with World(1, shards=shards, bot=True) as w:
        bye, closing = await closing_bot(w, where, interrupted)
        await lose(w, how)
        lost = now()
        if where == 'cog' and not interrupted:
            await closing
            assert bye.error is None  # The client doesn't count as closed yet, so it has connected again
        elif interrupted and not shards:
            await w.ws().close(4000)  # Nobody reads the connection, but the thread of the heartbeats closes it in the end
            await settle()
            assert bye.error and bye.end == lost
        else:
            assert bye.error and bye.end == lost
        await closes(w, closing)


@both_clients
@places
@ctrl_c
@pytest.mark.parametrize('held', ['pause', 10, 'RESUMED'])
@fake_clock
async def test_closed_while_it_connects_again(shards, where, interrupted, held):
    """Several calls wait for the next connection, and a cleanup for them."""
    async with World(1, shards=shards, bot=True) as w:
        await w.log_in()
        await fill(w)
        calls = [await change(w, i) for i in range(3)]
        await add_cleanup(w, where, lambda: asyncio.wait(calls))
        wires = len(w.server.wires)
        if held == 'pause':
            w.pause = 30.0
            w.next(refuse=500)
        else:
            w.next(hold={held})
        await lose(w)
        await w.until(lambda: len(w.server.wires) > wires or held == 'pause')
        await asyncio.sleep(1)
        assert not any(c.done() for c in calls)
        if interrupted:
            await interrupt(w)
        closing = asyncio.create_task(w.client.close())
        await settle()
        if where == 'cog' and not interrupted:
            assert not any(c.done() for c in calls)
            await release(w)
            await closing
            assert [c.exception() for c in calls] == [None] * 3
        else:
            assert all(c.done() and isinstance(c.exception(), ConnectionResetError) for c in calls)
            await release(w)
        await closes(w, closing)


@pytest.mark.parametrize('held', [10, 'READY'])
@fake_clock
async def test_closed_during_the_first_attempt(held):
    """The connection comes after all, and is lost again. Shards close it at once."""
    async with World(1) as w:
        await w.log_in()
        await w.client.close()
        await w.task
        w.client.clear()
        await asyncio.sleep(5)
        gate = asyncio.Event()
        bye = Goodbye(w)

        async def cleanup():
            await gate.wait()
            await fill(w)
            await bye()

        await add_cleanup(w, 'translator', cleanup)
        wires = len(w.server.wires)
        w.next(hold={held})
        w.task = asyncio.create_task(w.client.start(w.gateway.token))
        await w.until(lambda: len(w.server.wires) > wires)
        await settle()
        assert (w.client.ws is None) == (held == 10)
        closing = asyncio.create_task(w.client.close())
        await settle()
        connects = w.seen['connect']
        await w.server.wires[-1].release()
        await w.until(lambda: w.seen['connect'] > connects)
        gate.set()
        await asyncio.sleep(1)
        assert bye.waits
        await lose(w)
        assert bye.error
        await closes(w, closing)


@fake_clock
async def test_logged_in_after_the_closing():
    """The attempt was under way, and the HTTP session ends it in a moment. No call may use it until then."""
    async with World(1) as w:
        await w.log_in()
        wires = len(w.server.wires)
        w.next(hold={10})
        await lose(w)
        await w.until(lambda: len(w.server.wires) > wires)
        await w.client.close()
        resumed = w.seen['resumed']
        await release(w)
        await w.until(lambda: w.seen['resumed'] > resumed)
        with pytest.raises(ConnectionResetError):
            await w.client.change_presence()
        await w.server.wires[-1].abort()
        await w.task


@both_clients
@places
@pytest.mark.parametrize('reconnect, code', [(True, 4014), (True, 4013), (False, 4000)])
@fake_clock
async def test_connection_ends_for_good(shards, where, reconnect, code):
    """Nobody has called close(), so this does. The cleanup waits for calls that have waited since before."""
    with pytest.raises((discord.ConnectionClosed, discord.PrivilegedIntentsRequired)):
        async with World(1, shards=shards, bot=True, reconnect=reconnect) as w:
            await w.log_in()
            await fill(w)
            calls = [await change(w, i) for i in range(2)]
            await add_cleanup(w, where, lambda: asyncio.wait(calls))
            w.wire().conn.close(code)
            await w.flush()
            await settle()
            assert all(c.done() and isinstance(c.exception(), ConnectionResetError) for c in calls)
            assert await finishes(w.task, 10), 'start() never ends'


@places
@ctrl_c
@fake_clock
async def test_each_shard_on_its_own(where, interrupted):
    """One shard loses its connection, and a change for the other one is still sent."""
    async with World(1, OTHER, shards=2, bot=True) as w:
        await w.log_in()
        byes = [Goodbye(w, shard_id=i) for i in range(2)]

        async def cleanup():
            await asyncio.gather(*(bye() for bye in byes))

        await add_cleanup(w, where, cleanup)
        await fill(w)
        if interrupted:
            await interrupt(w)
        closing = asyncio.create_task(w.client.close())
        await asyncio.sleep(1)
        await lose(w, shard=0)
        other = w.wire(1)
        if where == 'translator' or interrupted:
            assert byes[0].error and byes[1].waits
        await closing
        assert byes[1].error is None and other.conn.data(3)[-1]['activities'][0]['name'] == 'bye'


@fake_clock
async def test_shard_stops_for_good_while_another_one_connects():
    """The client only notices when it is done with the other one."""
    with pytest.raises(discord.PrivilegedIntentsRequired):
        async with World(1, OTHER, shards=2) as w:
            await w.log_in()
            await fill(w)
            waiting = await change(w, 'waiting', shard_id=0)
            w.next(hold={10})
            await lose(w, shard=1)
            w.wire(0).conn.close(4014)
            await w.flush()
            await settle()
            assert not w.task.done() and isinstance(waiting.exception(), ConnectionResetError)
            await w.server.wires[-1].release()
            assert await finishes(w.task, 10)


@pytest.mark.parametrize('first', ['works', 'is refused', 'fails later'])
@pytest.mark.parametrize('waits', [False, True])
@fake_clock
async def test_connect_is_called_again(first, waits):
    """connect() was cancelled and the client not closed. While the second one runs, changes wait for its next connection."""
    async with World(1) as w:
        await w.log_in()
        await fill(w)
        waiting = [await change(w, i) for i in range(3)] if waits else []
        await interrupt(w)
        old, logins = w.ws(), sum(w.seen.values())
        if first == 'is refused':
            w.next(refuse=500)  # The next one resumes the session
        w.next(hold={'READY', 'RESUMED'})
        w.task = asyncio.create_task(w.client.connect())
        await w.until(lambda: w.server.wires[-1].held)
        await old.close(4000)  # The thread of the heartbeats does that, as nobody has read this connection
        await settle()
        assert not any(c.done() for c in waiting)
        if first == 'fails later':
            await w.server.wires[-1].abort()
        else:
            await release(w)
        await w.until(lambda: sum(w.seen.values()) > logins)
        await w.log_in()
        for c in waiting:
            await c
        if waits:
            assert_shown(w, '2')
        await fill(w, 4 if waits else 5)
        sixth = await change(w, 'sixth')
        await lose(w)
        assert not sixth.done()
        await sixth
        assert_shown(w, 'sixth')
        # And it ends like the first one
        await asyncio.sleep(21)
        await fill(w)
        last = await change(w, 'last')
        await interrupt(w)
        await w.ws().close(4000)
        await settle()
        assert isinstance(last.exception(), ConnectionResetError)


@fake_clock
async def test_change_between_two_connections_that_are_both_open():
    """The second one has sent its login, and has no READY yet. So the change goes to the first one, and the new session hasn't got it."""
    async with World(1) as w:
        await w.log_in()
        await interrupt(w)
        w.next(hold={'READY'})
        logins = w.seen['connect']
        w.task = asyncio.create_task(w.client.connect())
        await w.until(lambda: w.server.wires[-1].held)
        await w.client.change_presence(activity=discord.Game('between'))
        await release(w)
        await w.until(lambda: w.seen['connect'] > logins)
        await w.up(1)
        assert (seen(w), w.client.get_guild(1).me.activity) == (None, None)


@fake_clock
async def test_sixth_change_between_two_connections_that_are_both_open():
    """Discord would ignore it in the old session. It waits, and is the first one of the new session."""
    async with World(1) as w:
        await w.log_in()
        await fill(w)
        await interrupt(w)
        w.next(hold={'READY'})
        logins = w.seen['connect']
        w.task = asyncio.create_task(w.client.connect())
        await w.until(lambda: w.server.wires[-1].held)
        sixth = asyncio.create_task(w.client.change_presence(activity=discord.Game('sixth')))
        await settle()
        assert not sixth.done()
        await release(w)
        await w.until(lambda: w.seen['connect'] > logins)
        await w.up(1)
        await sixth
        assert seen(w) == w.client.get_guild(1).me.activity.name == 'sixth'


@both_clients
@fake_clock
async def test_cleanup_calls_connect(shards):
    """That does nothing while the client closes."""
    async with World(1, shards=shards, bot=True) as w:
        await w.log_in()
        bye = Goodbye(w)

        async def cleanup():
            await w.client.connect()
            await bye()

        await add_cleanup(w, 'translator', cleanup)
        await fill(w)
        closing = asyncio.create_task(w.client.close())
        await asyncio.sleep(1)
        assert bye.waits
        await lose(w)
        assert bye.error
        await closes(w, closing)


@fake_clock
async def test_shard_is_connected_again_after_ctrl_c():
    """Nobody does that but the user. Calls work once it is logged in, and don't wait for that."""
    async with World(1, OTHER, shards=2) as w:
        await w.log_in()
        await interrupt(w)
        shard = w.client.get_shard(1)
        await shard.disconnect()
        w.next(hold={'READY'})
        await shard.connect()
        await settle()
        with pytest.raises(ConnectionResetError):
            await w.client.change_presence(shard_id=1)
        connects = w.seen['connect']
        await w.server.wires[-1].release()
        await w.until(lambda: w.seen['connect'] > connects)
        await w.client.change_presence(activity=discord.Game('again'), shard_id=1)
        assert seen(w, 1) == 'again'
        await fill(w, 4, shard_id=1)
        waiting = await change(w, 'waiting', shard_id=1)
        await lose(w, shard=1)
        assert isinstance(waiting.exception(), ConnectionResetError)


@fake_clock
async def test_shard_that_the_user_disconnected():
    """Only the user can connect it again. Until then no call waits, also not in a cleanup."""
    async with World(1, OTHER, shards=2, bot=True) as w:
        await w.log_in()
        await fill(w)
        bye = Goodbye(w, shard_id=1)
        await add_cleanup(w, 'cog', bye)
        waiting = await change(w, 'waiting', shard_id=1)
        await w.client.get_shard(1).disconnect()
        await settle()
        assert isinstance(waiting.exception(), ConnectionResetError)
        start = now()
        await w.client.close()
        assert bye.error and now() == start


@both_clients
@pytest.mark.parametrize('seed', range(40))
@fake_clock
async def test_random_orders(shards, seed):
    """Ctrl+C, a loss, close(), a second close() and calls, in any order, with cleanups that wait for some of the calls."""
    random_ = random.Random(seed)
    async with World(1, shards=shards, bot=True) as w:
        await w.log_in()
        await fill(w, random_.randint(3, 5))
        calls, closings = [], []

        async def cleanup():
            for _ in range(random_.randint(1, 3)):
                calls.append(await change(w, len(calls)))
                await asyncio.sleep(random_.choice([0, 0, 1, 8]))
            await asyncio.wait(calls)

        for where in random_.sample(['cog', 'translator'], random_.randint(1, 2)):
            await add_cleanup(w, where, cleanup)
        for _ in range(2):
            w.next(hold={random_.choice([10, 'RESUMED', 'READY', 'nothing'])})
        steps = ['ctrl-c'] * random_.randint(0, 1) + ['lose'] * random_.randint(1, 2) + ['close'] * 2
        steps += ['call'] * 2 + ['release'] * 2
        random_.shuffle(steps)
        for step in steps:
            if step == 'ctrl-c':
                w.task.cancel()
            elif step == 'lose' and w.server.wires[-1].conn.open:
                how = random_.choice(['aborted', 'closed', 'asked to reconnect', 'timed out'])
                await lose(w, how, wire=w.server.wires[-1])
            elif step == 'close':
                closings.append(asyncio.create_task(w.client.close()))
            elif step == 'call':
                calls.append(await change(w, len(calls)))
            elif step == 'release':
                await release(w)
            for _ in range(random_.choice([0, 1, 3])):
                await asyncio.sleep(0)
            await asyncio.sleep(random_.choice([0, 0, 1, 6]))
        w.server.plans.clear()
        await release(w)
        for closing in closings:
            assert await finishes(closing, 300), 'close() never ends'
        for c in calls:
            assert c.done() and (c.exception() is None or isinstance(c.exception(), ConnectionResetError))
