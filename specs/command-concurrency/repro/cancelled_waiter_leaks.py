"""Cancelled waiters leave things behind.

If they are cancelled right after one was woken, an unused entry stays in MaxConcurrency._mapping.
Otherwise their futures stay in the queue until the next release.
"""

import asyncio

from discord.ext import commands
from fakebot import GUILD, OTHER_GUILD, finish, make_bot, settle


async def futures_stay() -> bool:
    bot = await make_bot()
    bot.message('hello', 1)
    message = bot.cached_messages[0]
    limiter = commands.MaxConcurrency(1, per=commands.BucketType.default, wait=True)
    await limiter.acquire(message)
    for _ in range(30):
        task = asyncio.create_task(limiter.acquire(message))
        await settle()
        task.cancel()
        await settle()
    print('30 waiters came and were cancelled:', limiter._mapping)
    return len(limiter._mapping[None]._waiters) == 30


async def entry_stays() -> bool:
    bot = await make_bot()

    @bot.command()
    @commands.max_concurrency(1, commands.BucketType.guild, wait=True)
    async def work(ctx):
        await bot.body(ctx)

    @work.add_check
    def remember_task(ctx):
        bot.tasks[ctx.author.id] = asyncio.current_task()
        return True

    for guild, names in ((GUILD, (1, 2, 3)), (OTHER_GUILD, (4, 5, 6))):
        for name in names:
            bot.message('!work', name, guild=guild)
            await settle()
        bot.finish(names[0])
        # Runs after the release and before the woken waiter, for example a bot that cancels its commands.
        asyncio.get_running_loop().call_soon(lambda: [bot.tasks[n].cancel() for n in names[1:]])
        await settle()
    mapping = work._max_concurrency._mapping
    print('running:', bot.running, '| started:', bot.order, '| tasks done:', all(t.done() for t in bot.tasks.values()))
    print('mapping:', mapping)
    return not bot.running and bot.order == [1, 4] and set(mapping) == {GUILD, OTHER_GUILD}


async def script() -> bool:
    return all([await case() for case in (entry_stays, futures_stay)])


finish(script)
