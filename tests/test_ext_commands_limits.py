"""max_concurrency and cooldowns, of ext.commands and of app_commands."""

from __future__ import annotations

import asyncio

from discord.ext import commands
import pytest

from fake_discord import FakeBot, settle

BucketType = commands.BucketType


def slots(command):
    """The keys that a limiter keeps a semaphore for. Empty if nobody uses the command."""
    return command._max_concurrency._mapping


async def invoke(bot, kind, name, user, **kwargs):
    if kind == 'slash':
        bot.slash(name, user, **kwargs)
    else:
        bot.message('!' + name, user, **kwargs)
    await settle()


async def end(bot, user):
    bot.finish(user)
    await settle()


text_and_slash = pytest.mark.parametrize('kind', ['text', 'slash'])


# max_concurrency


@pytest.mark.asyncio
async def test_limit_holds_after_somebody_waited():
    bot = await FakeBot.create()

    @bot.command()
    @commands.max_concurrency(1, BucketType.guild, wait=True)
    async def work(ctx):
        await bot.body(ctx)

    await invoke(bot, 'text', 'work', 1)
    await invoke(bot, 'text', 'work', 2)
    await end(bot, 1)
    assert bot.running == {2}
    await invoke(bot, 'text', 'work', 3)
    assert bot.running == {2}
    await end(bot, 2)
    assert bot.running == {3}
    await end(bot, 3)
    assert slots(work) == {}


@pytest.mark.asyncio
async def test_waiting_commands_run_in_order_although_new_ones_arrive():
    bot = await FakeBot.create()

    @bot.command()
    @commands.max_concurrency(1, wait=True)
    async def work(ctx):
        await bot.body(ctx)

    for user in (1, 2, 3):
        await invoke(bot, 'text', 'work', user)
    for user in range(4, 20):
        # A command ends, and a message arrives in the same iteration of the event loop
        bot.finish(user - 3)
        await invoke(bot, 'text', 'work', user)
    assert bot.order == list(range(1, 18))
    for user in (17, 18, 19):
        await end(bot, user)
    assert bot.order == list(range(1, 20))
    assert bot.most == 1
    assert slots(work) == {}


@pytest.mark.parametrize('kind', ['text'])
@pytest.mark.asyncio
async def test_cancelled_waiter_gives_no_slot_away(kind):
    bot = await FakeBot.create()

    @bot.hybrid_command()
    @commands.max_concurrency(1, wait=True)
    async def work(ctx):
        await bot.body(ctx)

    bot.remember_tasks(work)
    for user in (1, 2, 3):
        await invoke(bot, kind, 'work', user)
    bot.tasks[2].cancel()
    await settle()
    await invoke(bot, kind, 'work', 4)
    assert bot.running == {1}
    for user in (1, 3, 4):
        await end(bot, user)
    assert bot.order == [1, 3, 4]
    assert bot.most == 1
    assert slots(work) == {}


@text_and_slash
@pytest.mark.asyncio
async def test_waiter_that_is_cancelled_after_its_turn_came_passes_the_slot_on(kind):
    bot = await FakeBot.create()

    @bot.hybrid_command()
    @commands.max_concurrency(1, wait=True)
    async def work(ctx):
        await bot.body(ctx)

    bot.remember_tasks(work)
    for user in (1, 2, 3):
        await invoke(bot, kind, 'work', user)
    bot.finish(1)
    # Runs after the slot was given to 2, and before 2 runs
    asyncio.get_running_loop().call_soon(bot.tasks[2].cancel)
    await settle()
    assert bot.running == {3}
    await end(bot, 3)
    assert slots(work) == {}


@pytest.mark.asyncio
async def test_limiter_accepts_messages():
    bot = await FakeBot.create()
    bot.message('hello', 1)
    message = bot.cached_messages[0]
    limiter = commands.MaxConcurrency(1, per=BucketType.guild, wait=False)
    await limiter.acquire(message)
    with pytest.raises(commands.MaxConcurrencyReached):
        await limiter.acquire(message)
    await limiter.release(message)
    await limiter.acquire(message)
