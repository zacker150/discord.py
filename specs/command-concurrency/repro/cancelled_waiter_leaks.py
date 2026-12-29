"""Waiters that are cancelled right after one was woken leave an unused entry in MaxConcurrency._mapping."""

import asyncio

from discord.ext import commands
from fakebot import GUILD, OTHER_GUILD, finish, make_bot, settle


async def script() -> bool:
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


finish(script)
