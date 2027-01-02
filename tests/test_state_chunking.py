"""Member requests: Guild.chunk, Guild.query_members and the library's own, when sends fail and answers don't come."""

from __future__ import annotations

import asyncio
import itertools

import pytest

import discord
from discord import app_commands
from discord.ext import commands
from discord.state import ChunkRequest
from fakes import clock, payloads
from fakes.clock import fake_clock, settle, until
from state_world import BIG, BOT, OTHER_SHARD, World, finishes, guild, member, turns


@fake_clock
async def test_new_session_ends_old_requests():
    """A shard gets a new session after on_ready, while chunk() waits."""
    async with World(1, shards=1) as w:
        await w.log_in()
        task = w.chunk()
        await settle()
        await w.new_session()
        await w.log_in()
        assert await finishes(task)


@fake_clock
async def test_new_session_requests_members():
    """The same. The members of the guild are requested in the new session."""
    async with World(1, shards=1) as w:
        await w.log_in()
        w.chunk()
        await settle()
        await w.new_session()
        await w.up(1, members=BIG)
        assert len(w.requests()) == 1


@pytest.mark.parametrize('kind', ['chunk', 'query'])
@fake_clock
async def test_request_ends_during_its_send(kind):
    """A READY ends the request while the write buffer is full. The send returns after that."""
    async with World(1) as w:
        await w.log_in()
        w.slow_sends(lambda: asyncio.sleep(30))
        guild = w.client.get_guild(1)
        task = asyncio.create_task(guild.chunk() if kind == 'chunk' else guild.query_members('a'))
        await settle()
        assert len(w.requests()) == 1
        await w.new_session()
        await w.log_in()
        assert w.state._chunk_requests == {} and w.state._member_queries == {}
        await asyncio.sleep(16)  # query_members would then wait for 30 s
        assert task.done()
        assert kind == 'chunk' or isinstance(task.exception(), asyncio.TimeoutError)


@pytest.mark.parametrize('kind', ['chunk', 'query'])
@fake_clock
async def test_answer_comes_before_the_send_returns(kind):
    """The write buffer is full, so the send waits although the message is on its way."""
    async with World(1) as w:
        await w.log_in()
        w.slow_sends(lambda: asyncio.sleep(1))
        guild = w.client.get_guild(1)
        task = asyncio.create_task(guild.chunk() if kind == 'chunk' else guild.query_members('a'))
        await settle()
        await w.answer(w.requests()[0])
        await asyncio.sleep(10)
        assert len(task.result()) == 3


@fake_clock
async def test_chunk_after_a_failed_send():
    async with World(1) as w:
        await w.log_in()
        w.behave(broken=True)
        first = w.chunk()
        assert await finishes(first) and isinstance(first.exception(), ConnectionResetError)
        await w.reconnect()
        second = w.chunk()
        await settle()
        await w.answer(w.requests()[0])
        assert await finishes(second) and len(second.result()) == 3


@fake_clock
async def test_first_caller_gives_up_before_the_send():
    """The rate limiter holds the send. The second caller still waits for it."""
    async with World(1) as w:
        await w.log_in()
        w.use_up_rate_limit()
        first = asyncio.create_task(asyncio.wait_for(w.client.get_guild(1).chunk(), 5))
        await settle()
        second = w.chunk()
        await asyncio.sleep(120)
        assert isinstance(first.exception(), asyncio.TimeoutError)
        await w.answer(w.requests()[0])
        assert await finishes(second) and len(second.result()) == 3


@pytest.mark.parametrize('drain', [0, 5])
def test_first_caller_is_cancelled_at_any_moment(drain):
    async def main(ticks):
        async with World(1) as w:
            await w.log_in()
            w.slow_sends(lambda: turns(drain))
            first, second = w.chunk(), w.chunk()
            await turns(ticks)
            first.cancel()
            await settle()
            for request in w.requests():
                await w.answer(request)
            assert len(second.result()) == 3 and w.state._chunk_requests == {}
            assert w.client.get_guild(1).get_member(3)

    for ticks in range(15):
        clock.run(main(ticks))


def test_caller_is_cancelled_as_the_send_fails():
    async def main(ticks):
        async with World(1) as w:
            await w.log_in()
            w.behave(broken=True)
            task = w.chunk()
            await turns(ticks)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await settle()
            assert w.state._chunk_requests == {}

    for ticks in range(10):
        clock.run(main(ticks))


@fake_clock
async def test_every_caller_gets_the_error():
    async with World(1) as w:
        await w.log_in()
        w.behave(broken=True)
        tasks = [w.chunk() for _ in range(3)]
        await settle()
        assert [task.done() for task in tasks] == [True] * 3
        assert all(isinstance(task.exception(), ConnectionResetError) for task in tasks)


@pytest.mark.parametrize('shards', [None, 1])
@fake_clock
async def test_start_up_waits_for_the_rate_limit(shards):
    """The 5 seconds for each guild start when its request is sent. They would be over before that."""
    async with World(1, 2, shards=shards) as w:
        w.use_up_rate_limit()
        await w.up(1, 2, members=BIG)
        await asyncio.sleep(58)
        assert w.requests() == [] and w.count('ready') == 0
        await asyncio.sleep(3)
        for request in w.requests():
            await w.answer(request)
        assert w.count('guild_available', 1) == 0
        await asyncio.sleep(3)
        assert w.count('guild_available', 1) == 1 and w.count('guild_available', 2) == 1 and w.client.is_ready()


# Requests without an answer


@pytest.mark.parametrize('shards', [None, 1])
@fake_clock
async def test_request_is_lost_and_the_session_resumed(shards):
    async with World(1, shards=shards) as w:
        await w.log_in()
        w.behave(blackhole=True)
        task = w.chunk()
        await settle()
        assert w.requests() == [] and not task.done()
        await w.reconnect()
        await asyncio.sleep(31)
        assert len(w.requests()) == 1
        await w.answer(w.requests()[0])
        assert await finishes(task) and len(task.result()) == 3


@fake_clock
async def test_request_is_refused():
    async with World(1) as w:
        await w.log_in()
        task = w.chunk()
        await settle()
        await w.rate_limited(w.requests()[0], 20.5)
        await asyncio.sleep(20.4)
        assert len(w.requests()) == 1
        await asyncio.sleep(0.2)
        assert len(w.requests()) == 2
        await w.answer(w.requests()[1])
        assert await finishes(task) and len(task.result()) == 3


@fake_clock
async def test_restart_within_30_seconds():
    """The gateway itself refuses the requests of the second start-up. The members come later."""
    async with World(1) as w:
        w.behavior.manual_members = w.wire().conn.manual_members = False
        await w.up(1, members=BIG)
        await asyncio.sleep(10)
        assert w.client.is_ready() and w.client.get_guild(1).get_member(3)
        await w.reopen()
        await w.up(1, members=BIG)
        await asyncio.sleep(10)
        assert w.client.is_ready() and w.client.get_guild(1).get_member(3) is None
        await asyncio.sleep(20)
        assert w.client.get_guild(1).get_member(3)
        refused = [event for event in w.wire().conn.session.events if event['t'] == 'RATE_LIMITED']
        assert len(refused) == 1 and len(w.requests()) == 2


@pytest.mark.parametrize('retry_after', [20, 50])
@pytest.mark.parametrize('then', ['resumed', 'outage'])
@fake_clock
async def test_refused_request_waits_as_long_as_discord_says(then, retry_after):
    """The refusal comes before the send returns. Nothing that happens meanwhile sends the request earlier."""
    async with World(1) as w:
        await w.log_in()
        w.slow_sends(lambda: asyncio.sleep(1))
        task = w.chunk()
        await settle()
        await w.rate_limited(w.requests()[0], retry_after)
        await asyncio.sleep(5)
        if then == 'resumed':
            await w.reconnect()
        else:
            await w.down(1)
            await w.up(1)
        before = len(w.requests())
        await asyncio.sleep(retry_after - 5.1)
        assert len(w.requests()) == before
        await asyncio.sleep(0.2)
        assert len(w.requests()) == before + 1
        await w.answer(w.requests()[-1])
        assert await finishes(task) and len(task.result()) == 3


@fake_clock
async def test_guild_was_unavailable():
    """The guild goes down before it answers."""
    async with World(1) as w:
        await w.log_in()
        task = w.chunk()
        await settle()
        await w.down(1)
        await asyncio.sleep(600)
        await w.up(1, members=BIG)
        await asyncio.sleep(60)
        assert len(w.requests()) == 2
        await w.answer(w.requests()[1])
        assert await finishes(task) and len(task.result()) == 3


@fake_clock
async def test_answer_comes_after_the_resumed():
    """The request did arrive, so it isn't sent again."""
    async with World(1) as w:
        await w.log_in()
        task = w.chunk()
        await settle()
        request = w.requests()[0]
        await w.reconnect()
        await asyncio.sleep(5)
        await w.answer(request)
        await asyncio.sleep(60)
        assert len(task.result()) == 3 and w.requests() == [] and w.state._chunk_requests == {}


@fake_clock
async def test_half_an_answer_is_forgotten():
    """The connection is lost between two chunks. No member is listed twice."""
    async with World(1) as w:
        await w.log_in()
        task = w.chunk()
        await settle()
        old = w.requests()[0]
        await w.answer(old, ids=[1, 2], count=2)
        await w.reconnect()
        await asyncio.sleep(31)
        await w.answer(old, ids=[3], index=1, count=2)  # Too late
        assert not task.done()
        await w.answer(w.requests()[0], ids=[1, 2], count=2)
        await w.answer(w.requests()[0], ids=[3], index=1, count=2)
        assert sorted(m.id for m in task.result()) == [1, 2, 3]


@fake_clock
async def test_request_on_the_new_connection():
    """It was sent before the RESUMED, but on the connection that is resumed."""
    async with World(1) as w:
        await w.log_in()
        w.next(hold={'RESUMED'})
        await w.wire().abort()
        await until(lambda: w.server.wires[-1].held)
        await settle()
        task = w.chunk()
        await settle()
        assert len(w.requests()) == 1 and w.seen['resumed'] == 0
        await w.wire().release()
        await asyncio.sleep(60)
        assert len(w.requests()) == 1 and w.seen['resumed'] == 1
        await w.answer(w.requests()[0])
        assert await finishes(task)


@fake_clock
async def test_at_most_one_request_in_30_seconds():
    """Discord's limit for each guild holds, however often the connection is lost."""
    async with World(1) as w:
        await w.log_in()
        w.chunk()
        await settle()
        for _ in range(20):
            await w.reconnect()
            await asyncio.sleep(1.4)  # 28 s in total
            assert w.requests() == []
        await asyncio.sleep(3)
        assert len(w.requests()) == 1


@pytest.mark.parametrize('event', ['guild is back', 'resumed', 'both'])
@fake_clock
async def test_at_most_one_request_in_30_seconds_during_a_send(event):
    """The write buffer is full, so the send takes long, although Discord may have the request already."""
    async with World(1) as w:
        await w.log_in()
        w.slow_sends(lambda: asyncio.sleep(25))
        task = w.chunk()
        await asyncio.sleep(5)
        old = list(w.requests())
        assert len(old) == 1
        if event != 'guild is back':
            await w.reconnect()
            old = []
        if event != 'resumed':
            await w.down(1)
            await w.up(1, members=BIG)
        await asyncio.sleep(24)
        assert w.requests() == old
        await asyncio.sleep(2)
        assert len(w.requests()) == len(old) + 1
        await w.answer(w.requests()[-1])
        assert await finishes(task) and len(task.result()) == 3


@pytest.mark.parametrize('replaced', [False, True])
@fake_clock
async def test_slow_send_does_not_delay_the_next_one(replaced):
    """The 30 seconds begin with the write. If somebody has replaced send(), only its end is known."""
    async with World(1) as w:
        await w.log_in()
        w.slow_sends(lambda: asyncio.sleep(25))
        if replaced:
            w.ws().send = w.ws().socket.send_str
        w.chunk()
        await asyncio.sleep(31)
        await w.reconnect()
        await asyncio.sleep(1)
        assert len(w.requests()) == (0 if replaced else 1)
        await asyncio.sleep(24)
        assert len(w.requests()) == 1


@fake_clock
async def test_send_that_fails_does_not_delay_the_next_one():
    async with World(1) as w:
        await w.log_in()
        w.behave(broken=True)
        first = w.chunk()
        assert await finishes(first) and isinstance(first.exception(), ConnectionResetError)
        await w.reconnect()
        w.chunk()
        await settle()
        assert len(w.requests()) == 1


@fake_clock
async def test_other_shards_do_not_ask_again():
    async with World(1, OTHER_SHARD, shards=2) as w:
        await w.log_in()
        w.chunk(1), w.chunk(OTHER_SHARD)
        await settle()
        assert len(w.requests(0)) == 1 and len(w.requests(1)) == 1
        await w.reconnect(0)
        await asyncio.sleep(60)
        assert len(w.requests(0)) == 1 and len(w.requests(1)) == 1
        await w.reconnect(1)
        await asyncio.sleep(60)
        assert len(w.requests(0)) == 1 and len(w.requests(1)) == 1


@fake_clock
async def test_held_send_moves_to_the_new_connection():
    """The rate limiter of the old connection held it back when the connection was lost."""
    async with World(1) as w:
        await w.log_in()
        w.use_up_rate_limit()
        task = w.chunk()
        await settle()
        assert w.requests() == []
        await w.reconnect()
        await settle()
        assert len(w.requests()) == 1
        await w.answer(w.requests()[0])
        assert await finishes(task)


@fake_clock
async def test_query_members_is_not_sent_again():
    """It has a timeout instead."""
    async with World(1) as w:
        await w.log_in()
        task = asyncio.create_task(w.client.get_guild(1).query_members('a'))
        await settle()
        await w.reconnect()
        await asyncio.sleep(60)
        assert w.requests() == [] and isinstance(task.exception(), asyncio.TimeoutError)


@fake_clock
async def test_connection_is_down_when_a_request_is_due_again():
    async with World(1) as w:
        await w.log_in()
        task = w.chunk()
        await settle()
        await w.rate_limited(w.requests()[0], 10)
        w.behave(broken=True)
        assert await finishes(task) and isinstance(task.exception(), ConnectionResetError)
        await w.reconnect()
        task = w.chunk()
        await settle()
        await w.answer(w.requests()[0])
        assert await finishes(task) and len(task.result()) == 3


@pytest.mark.parametrize('change', ['opcode', 'nonce', 'no nonce', 'guild', 'twice', 'query'])
@fake_clock
async def test_details_of_rate_limited(change):
    async with World(1) as w:
        await w.log_in()
        guild = w.client.get_guild(1)
        task = asyncio.create_task(guild.query_members('a') if change == 'query' else guild.chunk())
        await settle()
        data = {'opcode': 8, 'retry_after': 5.0, 'meta': {'guild_id': '1', 'nonce': w.requests()[0]['nonce']}}
        again = change in ('no nonce', 'twice')
        if change == 'nonce':
            data['meta']['nonce'] = 'another'
        elif change == 'no nonce':
            del data['meta']['nonce']
        elif change == 'guild':
            data['meta']['guild_id'] = '7'
        for _ in range(2 if change == 'twice' else 1):
            if change == 'opcode':
                # Discord documents no other opcode, so the gateway doesn't send this
                w.handle({'op': 0, 't': 'RATE_LIMITED', 's': None, 'd': {**data, 'opcode': 4, 'meta': {}}})
            else:
                w.wire().conn.session.emit('RATE_LIMITED', data)
        await w.flush()
        await asyncio.sleep(10)
        assert len(w.requests()) == 1 + again
        if change == 'query':
            with pytest.raises(asyncio.TimeoutError):
                await task
        else:
            await w.answer(w.requests()[-1])
            assert await finishes(task)


# Requests of the library itself, which the callers of Guild.chunk can join


@fake_clock
async def test_only_the_caller_gets_the_error_of_a_failed_send():
    """The start-up and a caller of chunk() wait for the same members. The start-up needs them after the RESUMED."""
    async with World(1) as w:
        await settle()
        w.behave(broken=True)
        w.gateway.available(guild(1, BIG))
        w.arrive_now()
        first = w.chunk()
        await settle()
        assert isinstance(first.exception(), ConnectionResetError)
        w.next(hello_gate=asyncio.Event(), hold={'RESUMED'})
        await w.wire().abort()
        await settle()
        second = w.chunk()  # While the connection is down
        await settle()
        assert isinstance(second.exception(), ConnectionResetError)
        wire = w.server.wires[-1]
        wire.plan.hello_gate.set()
        await until(lambda: wire.held)
        await settle()
        third = w.chunk()  # Before the RESUMED
        await settle()
        assert len(w.requests()) == 1
        await wire.release()
        await asyncio.sleep(1)
        assert w.seen['resumed'] == 1 and len(w.requests()) == 1 and w.count('ready') == 0
        await w.answer(w.requests()[0])
        await asyncio.sleep(10)
        assert len(third.result()) == 3 and w.client.is_ready() and w.count('guild_available', 1) == 1


@fake_clock
async def test_new_session_after_a_failed_send():
    async with World(1, guild_ready_timeout=8) as w:  # The new session comes before the client waits for the members
        w.behave(broken=True)
        await w.up(1, members=BIG)
        await w.new_session()
        await w.up(1, members=BIG)
        assert len(w.requests()) == 1
        await w.answer(w.requests()[0])
        await asyncio.sleep(20)
        assert w.client.is_ready() and w.count('guild_available', 1) == 1 and w.state._chunk_requests == {}


@fake_clock
async def test_bot_is_removed_while_chunk_waits():
    async with World(1) as w:
        await w.log_in()
        task = w.chunk()
        await settle()
        await w.answer(w.requests()[0], ids=[1, 2], count=2)
        await w.gone(1)
        await w.answer(w.requests()[0], ids=[3], index=1, count=2)
        assert await finishes(task) and [m.id for m in task.result()] == [1, 2]
        assert w.state._chunk_requests == {}


@fake_clock
async def test_no_request_for_a_removed_guild():
    """The ready task hasn't seen the guild yet when the bot is removed from it."""
    async with World(1) as w:
        await settle()
        w.gateway.available(guild(1, BIG))
        w.gateway.delete(1, outage=False)
        w.arrive_now()
        await asyncio.sleep(10)
        assert w.requests() == [] and w.state._chunk_requests == {} and w.client.is_ready()


@fake_clock
async def test_close_while_chunk_waits():
    async with World(1) as w:
        await w.log_in()
        task = w.chunk()
        await settle()
        await w.answer(w.requests()[0], ids=[1, 2], count=2)
        await w.client.close()
        assert await finishes(task) and [m.id for m in task.result()] == [1, 2]


@pytest.mark.parametrize('kind', ['close', 'ready', 'removed'])
def test_requests_end_at_any_moment(kind):
    """Something ends all requests. Nobody waits forever, and nothing is left."""

    async def main(ticks):
        async with World(1) as w:
            await w.log_in()
            if kind == 'ready':  # The client has logged in again, but its READY isn't there yet
                w.next(hold={'READY'})
                w.wire().conn.signal(9, False)
                await w.server.flush()
                await until(lambda: w.server.wires[-1].held)
                await settle()
            w.slow_sends(lambda: asyncio.sleep(0.001))
            guild = w.client.get_guild(1)
            tasks = [w.chunk(), w.chunk(), asyncio.create_task(guild.query_members('a'))]
            await turns(ticks)
            if kind == 'close':
                await w.client.close()
            elif kind == 'ready':
                await w.wire().release()
            else:
                w.gateway.delete(1, outage=False)
                await w.server.flush()
            done, pending = await asyncio.wait(tasks, timeout=29)
            for task in done:
                # query_members() raises the last one at once, and not only after its 30 seconds
                expected = (type(None), ConnectionResetError)
                if task is tasks[-1]:
                    expected = (asyncio.TimeoutError,)
                    if kind == 'ready':  # Its connection was closed
                        expected += (ConnectionResetError,)
                assert isinstance(task.exception(), expected)
            assert not pending
            assert not [request for request in w.state._chunk_requests.values() if request.waiters] and not w.state._member_queries

    for ticks in range(1, 13):
        clock.run(main(ticks))


def translator_waits_for(wait):
    """A translator whose unload(), which close() waits for, waits for something itself."""

    class Translator(app_commands.Translator):
        async def unload(self):
            await wait()

        async def translate(self, string, locale, context):
            return None

    return Translator()


def cog_waits_for(wait):
    class Cog(commands.Cog):
        async def cog_unload(self):
            await wait()

    return Cog()


@pytest.mark.parametrize('first', ['request', 'close'])
@pytest.mark.parametrize('lost', [False, True])
@pytest.mark.parametrize('shards', [None, 1])
@fake_clock
async def test_close_ends_the_request_that_a_translator_waits_for(shards, lost, first):
    """Only the end of close() ended it, which waited for the translator."""
    async with World(1, shards=shards) as w:
        await w.log_in()
        requests, results = [], []
        if first == 'request':
            requests.append(w.chunk())
            await settle()
            await w.answer(w.requests()[0], ids=[1, 2], count=2)

        async def wait():
            if not requests:
                requests.append(w.chunk())
            if lost:
                await settle()
                await w.wire().abort()
            results.append([m.id for m in await requests[0]])

        await app_commands.CommandTree(w.client).set_translator(translator_waits_for(wait))
        assert await finishes(asyncio.create_task(w.client.close()), 5)
        assert results == [[1, 2] if first == 'request' else []]
        assert await finishes(w.task, 5) and w.state._chunk_requests == w.state._member_queries == {}


@fake_clock
async def test_requests_that_join_another_one_during_close():
    """A guild comes back while the client closes, and the library asks for its members itself."""
    async with World(1) as w:
        await w.up(1, members=BIG)
        await asyncio.sleep(40)
        results = []

        async def wait():
            await w.down(1)
            await w.up(1, members=BIG)
            assert w.state._chunk_requests
            results.append(await w.client.get_guild(1).chunk())
            with pytest.raises(asyncio.TimeoutError):
                await w.client.get_guild(1).query_members('u')

        await app_commands.CommandTree(w.client).set_translator(translator_waits_for(wait))
        assert await finishes(asyncio.create_task(w.client.close()), 5) and results == [[]]


@pytest.mark.parametrize('when', ['before', 'during'])
@pytest.mark.parametrize(
    ('shards', 'end'),
    # If start() of a sharded client is cancelled, its shards are still read. See the next test.
    [(None, 'cancelled'), *((shards, end) for shards in (None, 1) for end in ('4014', '4004', 'lost', 'refused', 'crash'))],
)
@fake_clock
async def test_bot_closes_although_a_cog_waits_for_members(shards, end, when):
    """start() ends, so nobody reads the answer. Bot.close() runs cog_unload before the client counts as closed."""
    errors = {
        '4014': discord.PrivilegedIntentsRequired,
        'crash': TypeError,
        'cancelled': asyncio.CancelledError,
    }
    ended = []
    with pytest.raises(errors.get(end, discord.ConnectionClosed)):
        async with World(1, shards=shards, bot=True, reconnect=end not in ('lost', 'refused')) as w:
            await w.log_in()
            request = w.chunk() if when == 'before' else None
            await settle()

            async def wait():
                try:
                    ended.append(await (request or w.client.get_guild(1).chunk()))
                except ConnectionResetError as exc:  # As always without a connection
                    ended.append(exc)

            await w.client.add_cog(cog_waits_for(wait))
            if end == 'cancelled':  # As run() does on Ctrl+C
                w.task.cancel()
            elif end == 'crash':
                w.ws().received_message = None
                await w.up(1)
            elif end == 'lost':
                await w.wire().abort()
            else:
                w.wire().conn.close(4004 if end == 'refused' else int(end))
                await w.flush()
            assert await finishes(w.task, 10)
            # `async with` does the same
            assert await finishes(asyncio.create_task(w.client.close()), 10)
            assert len(ended) == 1 and (when == 'during' or ended == [[]])
            await w.task


@pytest.mark.parametrize('when', ['before', 'during'])
@pytest.mark.parametrize('lost', [False, True])
@fake_clock
async def test_a_shard_answers_a_cog_after_ctrl_c(lost, when):
    """run() cancels start(), but each shard has a task of its own that reads it, until it loses its connection.

    That was its second loss in a row, so the shard makes a pause before it asks for the next attempt.
    """
    with pytest.raises(asyncio.CancelledError):
        async with World(1, OTHER_SHARD, shards=2, bot=True) as w:
            await w.log_in()
            requests, ended = [], []

            def ask():
                requests.extend([w.chunk(1), w.chunk(OTHER_SHARD)])

            async def wait():
                if when == 'during':
                    ask()
                ended.append(await asyncio.gather(*requests))

            await w.client.add_cog(cog_waits_for(wait))
            await w.reconnect(0)
            w.pause = 500.0
            if when == 'before':
                ask()
                await settle()
            w.task.cancel()
            close = asyncio.create_task(w.client.close())
            await settle()
            if lost:
                await w.wire(0).abort()
                await settle()
            else:
                await w.answer(w.requests(0)[0])
            assert not ended
            await w.answer(w.requests(1)[0], shard=1)
            assert await finishes(close, 60)
            assert [len(members) for members in ended[0]] == [0 if lost else 3, 3]
            await w.task


@pytest.mark.parametrize('shards', [None, 1])
@fake_clock
async def test_cog_gets_members_while_the_bot_closes(shards):
    """Bot.close() while the client is connected. Even a lost connection comes back until the cogs are gone."""
    async with World(1, shards=shards, bot=True) as w:
        await w.log_in()
        ended = []

        async def wait():
            ended.append(await w.client.get_guild(1).chunk())

        await w.client.add_cog(cog_waits_for(wait))
        close = asyncio.create_task(w.client.close())
        await settle()
        await w.reconnect()
        await asyncio.sleep(31)
        await w.answer(w.requests()[0])
        assert await finishes(close, 5) and len(ended[0]) == 3


@pytest.mark.parametrize('close', [False, True])
@fake_clock
async def test_chunk_after_start_was_cancelled(close):
    """A client whose start() was cancelled is started again, with or without close() and clear()."""
    async with World(1) as w:
        await w.log_in()
        if close:
            await w.reopen()
        else:
            w.task.cancel()
            await settle()
            assert await w.chunk() == []
            await w.wire().abort()
            await asyncio.sleep(5)
            w.task = asyncio.create_task(w.client.connect())
            await w.until(lambda: w.seen['connect'] == 2)
        await w.log_in()
        task = w.chunk()
        await settle()
        await w.answer(w.requests()[0])
        assert await finishes(task, 1) and len(task.result()) == 3


@pytest.mark.parametrize('arrived', [[], [1, 2]])
@fake_clock
async def test_shard_is_disconnected_while_chunk_waits(arrived):
    """The bot disconnects a shard itself, so nothing brings the answer. Later calls joined the same request."""
    async with World(1, OTHER_SHARD, shards=2) as w:
        await w.log_in()
        other = w.chunk(OTHER_SHARD)
        tasks = [w.chunk(), w.chunk(), asyncio.create_task(w.client.get_guild(1).query_members('u'))]
        await settle()
        if arrived:
            (request,) = [request for request in w.requests() if not request['limit']]  # Not the query
            await w.answer(request, ids=arrived, count=2)
        await w.client.get_shard(0).disconnect()
        await settle()
        assert [[m.id for m in task.result()] for task in tasks[:2]] == [arrived] * 2
        assert isinstance(tasks[2].exception(), asyncio.TimeoutError)
        late = w.chunk()
        assert await finishes(late, 1) and isinstance(late.exception(), ConnectionResetError)

        # The other shard isn't affected
        await w.answer(w.requests(1)[0], shard=1)
        assert len(other.result()) == 3

        # It can ask again once the bot has connected it
        await asyncio.sleep(5)
        await w.client.get_shard(0).connect()
        await w.until(lambda: w.seen['connect'] == 3)
        await w.up(1)
        again = w.chunk()
        await settle()
        await w.answer(w.requests()[0])
        assert len(again.result()) == 3 and w.state._chunk_requests == {}


@pytest.mark.parametrize('slow', [False, True])
def test_requests_around_a_disconnect_of_their_shard(slow):
    """Before, while and after the shard closes its connection. Nobody waits longer than for that.

    If a task reads the socket, aiohttp first stops it. Until then the socket is open, and takes requests.
    """

    async def main(ticks):
        async with World(1, shards=1) as w:
            await w.log_in()
            gate = asyncio.Event()
            if slow:
                w.behave(close_gate=gate)
            else:
                w.slow_sends(lambda: asyncio.sleep(0.001))
            stop = asyncio.create_task(w.client.get_shard(0).disconnect())
            await turns(ticks)
            tasks = [w.chunk(), asyncio.create_task(w.client.get_guild(1).query_members('u'))]
            await settle()
            gate.set()
            done, pending = await asyncio.wait([stop, *tasks], timeout=5)
            assert not pending and w.state._chunk_requests == w.state._member_queries == {}
            for task in tasks:
                assert isinstance(task.exception(), (type(None), ConnectionResetError, asyncio.TimeoutError))

    for ticks in range(8):
        clock.run(main(ticks))


@fake_clock
async def test_members_after_the_bot_reconnects_a_shard():
    """The library asks for them itself. The old request must not stand in the way of the new one."""
    async with World(1, shards=1) as w:
        await w.up(1, members=BIG)
        assert len(w.requests()) == 1
        await w.client.get_shard(0).disconnect()
        assert await finishes(asyncio.create_task(w.client.wait_until_ready()), 5)
        await asyncio.sleep(5)
        await w.client.get_shard(0).connect()
        await w.until(lambda: w.seen['connect'] == 2)
        await w.up(1, members=BIG)
        await w.answer(w.requests()[0])
        assert w.client.get_guild(1).get_member(3) and w.state._chunk_requests == {}


@pytest.mark.parametrize('shards', [None, 1])
def test_close_ends_in_every_order(shards):
    """CloseReturns and CallsEnd of specs/ready-chunking, for every order of up to three of these steps.

    Discord answers every request that it gets. Then the bot closes, and a cog and a translator ask for members again. The
    connection can be lost before the translator gets its answer.
    """

    async def main(steps, lost):
        async with World(1, shards=shards, bot=True, manual=False) as w:
            await asyncio.sleep(10)
            guild, calls = w.client.get_guild(1), []

            def call(coro):
                calls.append(asyncio.create_task(coro))

            async def wait(lost=False):
                if lost:
                    await asyncio.sleep(31)  # Discord refuses a second request within 30 seconds
                    w.behave(hold={'GUILD_MEMBERS_CHUNK'})
                call(guild.chunk())
                if lost:
                    await settle()
                    await w.wire().abort()
                await asyncio.wait(calls)

            await w.client.add_cog(cog_waits_for(wait))
            await w.client.tree.set_translator(translator_waits_for(lambda: wait(lost)))
            for step in steps:
                if step == 'chunk':
                    call(guild.chunk())
                elif step == 'query':
                    call(guild.query_members('u'))
                elif step == 'limit':
                    w.use_up_rate_limit()
                elif step == 'lost':
                    await w.wire().abort()
                elif step == 'ctrl-c':
                    w.task.cancel()
                else:
                    await w.client.get_shard(0).disconnect()
                await turns(3)

            wire, sent = w.wire(), []
            closed = asyncio.create_task(w.client.close())
            closed.add_done_callback(lambda _: sent.extend(wire.conn.data(8)))
            assert await finishes(closed, 200), (steps, lost)
            assert all(task.done() for task in calls), steps
            await asyncio.sleep(100)
            assert wire.conn.data(8) == sent and w.state._chunk_requests == w.state._member_queries == {}, steps
            for task in calls:
                assert isinstance(task.exception(), (type(None), ConnectionResetError, asyncio.TimeoutError)), steps
            w.task.cancel()
            await asyncio.wait([w.task])
            if 'ctrl-c' in steps:
                assert w.task.cancelled()

    options = ['chunk', 'query', 'limit', 'lost', 'ctrl-c', *(['stop'] if shards else [])]
    for count in range(4):
        for steps, lost in itertools.product(itertools.permutations(options, count), (False, True)[: 4 - count]):
            try:
                clock.run(main(steps, lost))
            except asyncio.CancelledError:
                assert 'ctrl-c' in steps  # Of start(), at the end of the block


@pytest.mark.parametrize('cls', [discord.Client, discord.AutoShardedClient])
def test_close_after_the_event_loop_of_a_request_was_closed(cls):
    """Without asyncio.run(), nobody cancels the tasks of a loop that ends."""
    client, loop = cls(intents=discord.Intents.all()), asyncio.new_event_loop()
    request = ChunkRequest(1, 0, loop, lambda _: None)

    async def leave():
        await client._async_setup_hook()
        client._connection._chunk_requests[1] = request
        request.sending = asyncio.create_task(asyncio.sleep(100))
        waiting = asyncio.create_task(request.wait())
        await asyncio.sleep(0)
        return waiting

    waiting = loop.run_until_complete(leave())
    loop.close()
    asyncio.run(client.close())
    assert client._closing_task.done() and client._connection._chunk_requests == {}
    for task in (waiting, request.sending):
        task._log_destroy_pending = False


@fake_clock
async def test_overridden_close():
    """A subclass that asks for members in close() before it calls the library's close()."""
    async with World(1) as w:
        await w.log_in()
        close = w.client.close

        async def overridden():
            waiting = w.chunk()
            await settle()
            await close()
            await waiting

        w.client.close = overridden
        assert await finishes(asyncio.create_task(w.client.close()), 5)
        w.client.close = close


@fake_clock
async def test_chunk_after_close():
    async with World(1) as w:
        await w.log_in()
        await w.client.close()
        task = w.chunk()
        assert await finishes(task) and isinstance(task.exception(), ConnectionResetError)
        assert w.state._chunk_requests == {}


@fake_clock
async def test_guild_loads_as_the_client_closes():
    """The last event before the end. The library's request fails, and isn't kept for a RESUMED that can't come."""
    async with World() as w:
        await w.log_in()
        w.behave(hold={'GUILD_CREATE'})
        await w.join(7, BIG)
        (event,) = w.wire().held
        close = w.client.http.close

        async def close_http():
            await close()
            w.handle(event)

        w.client.http.close = close_http
        await w.client.close()
        w.client.http.close = close
        assert w.client.get_guild(7)
        await asyncio.sleep(60)
        assert w.state._chunk_requests == {}


@fake_clock
async def test_chunk_between_close_and_clear():
    """The rate limiter holds a request that was made after close()."""
    async with World(1) as w:
        await w.log_in()
        await w.client.close()
        w.use_up_rate_limit()
        task = w.chunk()
        await settle()
        w.client.clear()
        assert await finishes(task, 1) and w.state._chunk_requests == {}


@fake_clock
async def test_query_members_leaves_no_request():
    async with World(1) as w:
        await w.log_in()
        guild = w.client.get_guild(1)
        with pytest.raises(asyncio.TimeoutError):
            await guild.query_members('a')
        cancelled = asyncio.create_task(guild.query_members('a'))
        await settle()
        cancelled.cancel()
        await settle()
        w.behave(broken=True)
        with pytest.raises(ConnectionResetError):
            await guild.query_members('a')
        assert w.state._chunk_requests == {} and w.state._member_queries == {}


@pytest.mark.parametrize('end', ['removed', 'disconnected', 'close', 'reopen', 'clear'])
@fake_clock
async def test_query_members_ends_while_the_rate_limit_holds_it(end):
    """Its message went out a minute later, or raised the error of the closed connection."""
    async with World(1, shards=1) as w:
        await w.log_in()
        wire = w.wire()
        w.use_up_rate_limit()
        task = asyncio.create_task(w.client.get_guild(1).query_members('u'))
        await settle()
        if end == 'removed':
            await w.gone(1)
        elif end == 'disconnected':
            await w.client.get_shard(0).disconnect()
        elif end == 'close':
            await w.client.close()
        elif end == 'reopen':
            await w.reopen()
        else:
            w.client.clear()
        assert await finishes(task, 1) and isinstance(task.exception(), asyncio.TimeoutError)
        await asyncio.sleep(120)
        assert wire.conn.data(8) == w.requests() == [] and w.state._chunk_requests == w.state._member_queries == {}


@fake_clock
async def test_bot_is_removed_as_the_rate_limit_lets_a_query_go():
    """The client hears of it in the same moment, just before the turn of the message."""
    async with World(1) as w:
        await w.log_in()

        def remove():
            w.gateway.delete(1, outage=False)
            w.arrive_now()

        w.use_up_rate_limit()
        asyncio.get_running_loop().call_later(60, remove)
        task = asyncio.create_task(w.client.get_guild(1).query_members('u'))
        assert await finishes(task, 61) and isinstance(task.exception(), asyncio.TimeoutError)
        assert w.requests() == []


@fake_clock
async def test_query_members_has_30_seconds_after_the_rate_limit():
    async with World(1) as w:
        await w.log_in()
        w.use_up_rate_limit()
        answered, late = (asyncio.create_task(w.client.get_guild(1).query_members(name)) for name in 'ab')
        await asyncio.sleep(85)
        assert not answered.done()
        await w.answer(next(request for request in w.requests() if request['query'] == 'a'))
        assert len(answered.result()) == 3
        await asyncio.sleep(10)
        assert isinstance(late.exception(), asyncio.TimeoutError)


@fake_clock
async def test_member_leaves_and_joins_while_the_rate_limit_holds_a_query():
    """The answer is newer than that, so it has them."""
    async with World(1) as w:
        await w.log_in()
        w.use_up_rate_limit()
        task = asyncio.create_task(w.client.get_guild(1).query_members('u'))
        await settle()
        await removed(w, 2)
        await w.emit('GUILD_MEMBER_ADD', member(2))
        assert w.requests() == []
        await asyncio.sleep(61)
        await w.answer(w.requests()[0])
        assert sorted(m.id for m in await task) == [1, 2, 3]


@pytest.mark.parametrize('broken', [False, True])
def test_query_members_is_cancelled_at_any_moment(broken):
    """Its message isn't sent any more, and nothing is left. An error that came at the same moment isn't logged."""

    async def main(ticks):
        async with World(1) as w:
            await w.log_in()
            w.behave(broken=broken)
            w.use_up_rate_limit()
            held = asyncio.create_task(w.client.get_guild(1).query_members('a'))
            await settle()
            held.cancel()
            await settle()
            w.ws()._rate_limiter.sent.clear()
            task = asyncio.create_task(w.client.get_guild(1).query_members('b'))
            await turns(ticks)
            task.cancel()
            await asyncio.gather(held, task, return_exceptions=True)
            await asyncio.sleep(120)
            assert held.cancelled() and w.state._chunk_requests == w.state._member_queries == {}
            assert not [request for request in w.requests() if request['query'] == 'a']

    for ticks in range(10):
        clock.run(main(ticks))


@pytest.mark.parametrize('arrived', [False, True])
@pytest.mark.parametrize('end', ['new session', 'removed', 'close', 'clear'])
@fake_clock
async def test_query_members_ends_without_the_whole_answer(end, arrived):
    """An empty or partial list would say that the other members don't exist."""
    async with World(1) as w:
        await w.log_in()
        task = asyncio.create_task(w.client.get_guild(1).query_members('u'))
        await settle()
        if arrived:
            await w.answer(w.requests()[0], ids=[1, 2], count=2)
        if end == 'new session':
            await w.new_session()
        elif end == 'removed':
            await w.gone(1)
        elif end == 'close':
            await w.client.close()
        else:
            w.client.clear()
        assert await finishes(task, 1) and isinstance(task.exception(), asyncio.TimeoutError)
        assert w.state._chunk_requests == {} and w.state._member_queries == {}


@fake_clock
async def test_query_members_that_matches_nobody():
    async with World(1) as w:
        await w.log_in()
        task = asyncio.create_task(w.client.get_guild(1).query_members('u'))
        await settle()
        await w.answer(w.requests()[0], ids=[])
        assert await task == []


@fake_clock
async def test_converter_does_not_call_a_member_unknown_when_the_session_ends():
    async with World(1) as w:
        await w.log_in()
        converter = commands.MemberConverter()
        task = asyncio.create_task(converter.query_member_named(w.client.get_guild(1), 'u1'))
        await settle()
        await w.new_session()
        assert await finishes(task, 1) and isinstance(task.exception(), asyncio.TimeoutError)


VOICE = '70'  # A voice channel
NEW_USER = {
    'username': 'new name',
    'global_name': 'new global name',
    'avatar': 'new',
    'avatar_decoration_data': {'asset': 'new', 'sku_id': '7'},
    'primary_guild': {'identity_guild_id': '1', 'identity_enabled': True, 'tag': 'NEW', 'badge': 'new'},
}


def flags(**cached):
    return discord.MemberCacheFlags(**{'joined': False, 'voice': False, **cached})


def caching(**cached):
    """The options of a client that caches only these members, and requests none by itself."""
    return {'member_cache_flags': flags(**cached), 'chunk_guilds_at_startup': False}


def updated(id, user=None, **changes):
    """GUILD_MEMBER_UPDATE"""
    data = member(id, avatar=None, banner=None, **changes)
    return {**data, 'user': {**data['user'], **(user or {})}}


def voice_state(id, channel):
    return payloads.voice_state(id, guild_id='1', channel_id=channel, member=member(id))


def presence(id, **changes):
    return {
        'guild_id': '1',
        'user': {'id': str(id), **changes},
        'status': 'idle',
        'client_status': {'desktop': 'idle'},
        'activities': [{'name': 'a game', 'type': 0, 'created_at': 1}],
    }


async def removed(w, id):
    await w.emit('GUILD_MEMBER_REMOVE', {'user': member(id)['user']})


@fake_clock
async def test_chunk_with_cache_joins_one_without():
    """All members are cached, also those that came before the second call."""
    async with World(1, **caching()) as w:
        await w.log_in()
        first = w.chunk(cache=False)
        await settle()
        request = w.requests()[0]
        await w.answer(request, ids=[1, 2], count=2)
        assert w.client.get_guild(1).get_member(2) is None
        second = w.chunk(cache=True)
        await settle()
        await w.answer(request, ids=[3], index=1, count=2)
        await asyncio.gather(first, second)
        assert w.client.get_guild(1).get_member(2) and w.client.get_guild(1).get_member(3)


@pytest.mark.parametrize('cache', [False, True])
@fake_clock
async def test_member_leaves_before_the_end_of_the_answer(cache):
    """`cache` is that of the first call."""
    async with World(1, **caching()) as w:
        await w.log_in()
        first = w.chunk(cache=cache)
        await settle()
        request = w.requests()[0]
        await w.answer(request, ids=[1, 2], count=2)
        await removed(w, 2)
        await removed(w, 5)  # It isn't in the answer
        second = w.chunk(cache=True)
        await settle()
        await w.answer(request, ids=[3], index=1, count=2)
        assert [m.id for m in await first] == [m.id for m in await second] == [1, 3]
        guild = w.client.get_guild(1)
        assert guild.get_member(1) and guild.get_member(3) and guild.get_member(2) is None


@fake_clock
async def test_member_changes_before_it_is_cached():
    async with World(1, **caching()) as w:
        await w.log_in()
        first = w.chunk(cache=False)
        await settle()
        await w.answer(w.requests()[0], ids=[1, 2], count=2)
        for id in (2, 5):  # The answer doesn't have 5
            await w.emit('GUILD_MEMBER_UPDATE', updated(id, nick='new'))
        w.chunk(cache=True)
        await settle()
        guild = w.client.get_guild(1)
        assert guild.get_member(1).nick is None and guild.get_member(2).nick == 'new' and guild.get_member(5) is None
        assert w.count('member_update', 2) == 0
        await w.client.close()
        await first


@pytest.mark.parametrize('voice', [False, True])  # If False, users aren't cached either
@fake_clock
async def test_user_changes_before_the_member_is_cached(voice):
    async with World(1, **caching(voice=voice)) as w:
        await w.log_in()
        first = w.chunk(cache=False)
        await settle()
        await w.answer(w.requests()[0], ids=[1, 2], count=2)
        updates = []
        w.state.dispatch, dispatch = lambda *args: (updates.append(args), dispatch(*args)), w.state.dispatch
        for _ in range(2):
            await w.emit('GUILD_MEMBER_UPDATE', updated(2, NEW_USER))
        w.chunk(cache=True)
        await settle()
        user = w.client.get_guild(1).get_member(2)
        assert (user.name, user.global_name, user.avatar.key) == ('new name', 'new global name', 'new')
        assert user.avatar_decoration_sku_id == 7
        assert user.primary_guild.tag == 'NEW'
        assert [(args[1].name, args[2].name) for args in updates if args[0] == 'user_update'] == [('u2', 'new name')]
        await w.client.close()
        await first


@pytest.mark.parametrize('order', ['cached first', 'received first'])
@pytest.mark.parametrize('event', ['GUILD_MEMBER_UPDATE', 'PRESENCE_UPDATE'])
@fake_clock
async def test_change_reaches_a_received_member_besides_the_cached_one(event, order):
    """With voice-only caching, the cached member goes away and chunk(cache=True) then caches the received one."""
    async with World(1, **caching(voice=True)) as w:
        await w.log_in(channels=[payloads.channel(VOICE, type=2, bitrate=64000, user_limit=0)])
        guild = w.client.get_guild(1)
        first = w.chunk(cache=False)
        await settle()
        request = w.requests()[0]
        if order == 'cached first':
            await w.emit('VOICE_STATE_UPDATE', voice_state(2, VOICE))
        await w.answer(request, ids=[1, 2], count=2)
        if order == 'received first':
            await w.emit('VOICE_STATE_UPDATE', voice_state(2, VOICE))
        cached = guild.get_member(2)
        assert cached is not None

        if event == 'GUILD_MEMBER_UPDATE':
            await w.emit(event, updated(2, NEW_USER, nick='new'))
        else:
            await w.emit(event, presence(2, discriminator='0', **NEW_USER))
        # One of each, although there are two members
        assert w.count('user_update', 2, 2) == 1
        assert w.count('member_update' if event == 'GUILD_MEMBER_UPDATE' else 'presence_update', 2, 2) == 1

        await w.emit('VOICE_STATE_UPDATE', voice_state(2, None))
        assert guild.get_member(2) is None
        second = w.chunk(cache=True)
        await settle()
        new = guild.get_member(2)
        assert new is not cached
        assert (new.name, new.global_name, new.primary_guild.tag) == ('new name', 'new global name', 'NEW')
        if event == 'GUILD_MEMBER_UPDATE':
            assert new.nick == 'new'
        else:
            assert new.status is discord.Status.idle and new.activity.name == 'a game'
        await w.answer(request, ids=[3], index=1, count=2)
        assert new in await first and new in await second


@pytest.mark.parametrize('changed', [False, True])
@fake_clock
async def test_presence_of_a_received_member(changed):
    """Nobody has cached the member yet, nor the user."""
    async with World(1, **caching()) as w:
        await w.log_in()
        first = w.chunk(cache=False)
        await settle()
        await w.answer(w.requests()[0], ids=[1, 2], count=2)
        for id in (2, 5):  # The answer doesn't have 5
            await w.emit('PRESENCE_UPDATE', presence(id, **({'discriminator': '0', **NEW_USER} if changed else {})))
        w.chunk(cache=True)
        await settle()
        guild = w.client.get_guild(1)
        new = guild.get_member(2)
        assert new.status is discord.Status.idle and new.activity.name == 'a game'
        assert new.name == ('new name' if changed else 'u2')
        assert guild.get_member(1).status is discord.Status.offline and guild.get_member(5) is None
        assert w.count('user_update', 2, 2) == changed and w.count('presence_update', 2, 2) == 0
        await w.client.close()
        await first


@pytest.mark.parametrize('voice', [False, True])
@pytest.mark.parametrize('cache', [False, True])
@fake_clock
async def test_member_joins_before_the_end_of_the_answer(cache, voice):
    """2 leaves and joins again. 4 joins, and Discord's answer has it too. `cache` is that of the first call."""
    async with World(1, **caching(voice=voice)) as w:
        await w.log_in()
        first = w.chunk(cache=cache)
        await settle()
        request = w.requests()[0]
        await w.answer(request, ids=[1, 2], count=2)
        await removed(w, 2)
        for id in (2, 4):
            await w.emit('GUILD_MEMBER_ADD', member(id, nick='joined'))
        await w.emit('GUILD_MEMBER_UPDATE', updated(2, nick='new'))
        second = w.chunk(cache=True)
        await settle()
        await w.answer(request, ids=[3, 4], index=1, count=2)
        for task in (first, second):
            assert sorted(m.id for m in await task) == [1, 2, 3, 4]
        guild = w.client.get_guild(1)
        assert [guild.get_member(id) is not None for id in (1, 2, 3, 4)] == [True] * 4
        assert guild.get_member(2).nick == 'new' and guild.get_member(4).nick == 'joined'
        assert [m.nick for m in await first if m.id == 4] == ['joined']
        assert w.count('member_join', 2) == w.count('member_join', 4) == 1


@fake_clock
async def test_known_member_joins_again():
    """Voice has cached the member before the GUILD_MEMBER_ADD."""
    async with World(1, **caching(voice=True)) as w:
        await w.log_in(channels=[payloads.channel(VOICE, type=2, bitrate=64000, user_limit=0)])
        first = w.chunk(cache=False)
        await settle()
        await w.answer(w.requests()[0], ids=[1, 2], count=2)
        await removed(w, 2)
        await w.emit('VOICE_STATE_UPDATE', voice_state(2, VOICE))
        await w.emit('GUILD_MEMBER_ADD', member(2))
        await w.emit('VOICE_STATE_UPDATE', voice_state(2, None))
        w.chunk(cache=True)
        await settle()
        assert w.client.get_guild(1).get_member(2) is not None
        await w.client.close()
        assert [m.id for m in await first] == [1, 2]


async def send_answer(w, *members, **presences):
    """The whole answer to the last request."""
    data = {'members': members, 'chunk_index': 0, 'chunk_count': 1, 'nonce': w.requests()[-1]['nonce'], **presences}
    await w.emit('GUILD_MEMBERS_CHUNK', {**data, 'members': list(members)})


def ask(w, kind, **options):
    return w.chunk() if kind == 'chunk' else asyncio.create_task(w.client.get_guild(1).query_members('u', **options))


@pytest.mark.parametrize('rejoins', [False, True])
@pytest.mark.parametrize('kind', ['chunk', 'query'])
@fake_clock
async def test_member_leaves_before_the_answer(kind, rejoins):
    """The answer still has them. Without this, the cache would keep a member who isn't in the guild."""
    async with World(1, **caching(voice=True)) as w:
        await w.log_in()
        guild = w.client.get_guild(1)
        task = ask(w, kind)
        await settle()
        await removed(w, 2)
        if rejoins:
            await w.emit('GUILD_MEMBER_ADD', member(2, nick='joined'))
        await send_answer(w, member(2, nick='before leaving'), member(3))
        # The result of query_members() doesn't get those who join
        expected = {2: 'joined', 3: None} if rejoins and kind == 'chunk' else {3: None}
        assert {m.id: m.nick for m in await task} == expected
        assert {m.id: m.nick for m in guild.members if m.id != BOT} == expected


@pytest.mark.parametrize('kind', ['chunk', 'query'])
@fake_clock
async def test_cached_member_is_out_of_date(kind):
    """The events of an unavailable guild are lost. The result has what Discord answered, and the cache keeps its member.

    An answer about all members brings that up to date, because it also says who has left.
    """
    async with World(1, chunk_guilds_at_startup=False) as w:
        await w.log_in()
        guild = w.client.get_guild(1)
        await w.emit('GUILD_MEMBER_ADD', member(2, nick='old'))
        await w.down(1)
        await w.up(1, members=2)
        cached = guild.get_member(2)
        task = ask(w, kind)
        await settle()
        await send_answer(w, member(2, nick='new'))
        assert [m.nick for m in await task] == ['new']
        assert guild.get_member(2) is cached and cached.nick == ('new' if kind == 'chunk' else 'old')


@pytest.mark.parametrize('before', ['offline', 'dnd'])
@fake_clock
async def test_query_with_presences_for_a_cached_member(before):
    """The result has the presence that Discord answered. The cached member changes only with the event."""
    async with World(1, chunk_guilds_at_startup=False) as w:
        await w.log_in()
        cached = []
        w.state.dispatch, dispatch = lambda *args: (cached.append(args), dispatch(*args)), w.state.dispatch
        await w.emit('GUILD_MEMBER_ADD', member(2))
        if before != 'offline':
            await w.emit('PRESENCE_UPDATE', {**presence(2), 'status': before})
        cached.clear()
        task = ask(w, 'query', presences=True)
        await settle()
        await send_answer(w, member(2), presences=[presence(2)])
        assert [m.status for m in await task] == [discord.Status.idle]
        await w.emit('PRESENCE_UPDATE', presence(2))
        updates = [(old.raw_status, new.raw_status) for name, old, new in cached if name == 'presence_update']
        assert updates == [(before, 'idle')]


@pytest.mark.parametrize('kind', [None, 'chunk', 'query'])
@fake_clock
async def test_user_update_does_not_depend_on_an_open_request(kind):
    """The user is known, but not as a member of the guild."""
    async with World(1, **caching(voice=True)) as w:
        await w.log_in()
        user = w.state.store_user(member(2)['user'])
        if kind:
            task = ask(w, kind)
            await settle()
        await w.emit('GUILD_MEMBER_UPDATE', updated(2, NEW_USER))
        await w.emit('PRESENCE_UPDATE', presence(2, discriminator='0', **NEW_USER))
        assert w.count('user_update', 2, 2) == 0 and user.name == 'u2'
        if kind:
            await send_answer(w)
            await task


@fake_clock
async def test_request_without_an_answer_keeps_only_who_left():
    """It can stay open for a long time."""
    async with World(1, **caching()) as w:
        await w.log_in()
        task = w.chunk()
        await asyncio.sleep(3600)
        request = w.state._chunk_requests[1]

        def sizes():
            return {name: len(value) for name, value in vars(request).items() if hasattr(value, '__len__')}

        before = sizes()
        for id in range(100, 200):
            await w.emit('PRESENCE_UPDATE', presence(id))
            await w.emit('GUILD_MEMBER_UPDATE', updated(id))
        assert sizes() == before
        await removed(w, 100)
        assert sizes() == {**before, 'left': 1}
        await w.client.close()
        assert await task == []
