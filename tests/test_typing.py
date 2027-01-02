"""`async with channel.typing()` against the fake HTTP server. Discord shows each request as "is typing" for 10 seconds."""

import asyncio
import contextlib

import discord
import pytest
from discord.http import _Opening

from fakes import payloads
from fakes.clock import fake_clock
from fakes.http import Fault, Rest, memory


class Typed:
    """Discord, with the times at which it was told that the bot is typing."""

    def __init__(self):
        self.times = []
        self.rest = None

    def handle(self, method, path, query, body, now, *, files):
        self.times.append(asyncio.get_running_loop().time())
        return 204, {}, None


@contextlib.asynccontextmanager
async def channel():
    """A channel and the server behind it. Nothing may be typing any more at the end."""
    typed = Typed()
    typed.rest = rest = Rest()
    rest.mount(typed, ('POST', '/channels/5/typing'), auth=True)
    with memory(rest):
        async with discord.Client(intents=discord.Intents.none()) as client:
            await client.login('bot')
            guild = discord.Guild(data=payloads.guild(1, channels=[payloads.channel(5)]), state=client._connection)
            before = asyncio.all_tasks()
            yield guild.get_channel(5), typed
            count = len(typed.times)
            await asyncio.sleep(60)
            assert len(typed.times) == count, 'the bot types for ever'
            assert asyncio.all_tasks() == before


async def is_typing(typed):
    """Whether the bot goes on typing."""
    count = len(typed.times)
    await asyncio.sleep(12)
    return len(typed.times) > count


@fake_clock
async def test_enter_twice():
    async with channel() as (target, typed):
        typing = target.typing()
        async with typing:
            async with typing:
                assert await is_typing(typed)
            assert await is_typing(typed)


@pytest.mark.parametrize('first', ['a', 'b'])
@fake_clock
async def test_two_tasks(first):
    """They share one object. The bot types until the last one has finished, whichever that is."""
    async with channel() as (target, typed):
        typing, done = target.typing(), {'a': asyncio.Event(), 'b': asyncio.Event()}

        async def work(name):
            async with typing:
                await done[name].wait()

        tasks = {'a': asyncio.create_task(work('a'))}
        await asyncio.sleep(1)
        tasks['b'] = asyncio.create_task(work('b'))
        assert await is_typing(typed)
        done[first].set()
        await tasks.pop(first)
        assert await is_typing(typed)
        for name, task in tasks.items():
            done[name].set()
            await task


@fake_clock
async def test_second_entry_fails():
    async with channel() as (target, typed):
        typing = target.typing()
        async with typing:
            typed.rest.plans.append(Fault(403))
            with pytest.raises(discord.Forbidden):
                async with typing:
                    raise AssertionError('not reached')
            assert await is_typing(typed)


@fake_clock
async def test_one_after_the_other():
    async with channel() as (target, typed):
        typing = target.typing()
        for _ in range(2):
            start = asyncio.get_running_loop().time()
            typed.times.clear()
            async with typing:
                await asyncio.sleep(11)
            assert [time - start for time in typed.times] == [0, 5, 10]


@fake_clock
async def test_client_that_is_closed():
    """The bot's own code goes on, but the next start doesn't show that the bot is typing."""
    async with channel() as (target, typed):
        client = target.guild._state._get_client()
        async with target.typing():
            await asyncio.sleep(6)
            assert len(typed.times) == 2
            await client.close()
            client.clear()
            await client.login('bot')
            assert not await is_typing(typed)


@fake_clock
async def test_client_that_is_closed_before_the_background_task_begins():
    async with channel() as (target, typed):
        http = target.guild._state.http
        async with target.typing():
            http._opening.close()
            http._opening = _Opening()
            assert not await is_typing(typed)
