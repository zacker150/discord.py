"""Command.update(help=...) removes max_concurrency and the cooldown if they are above @command."""

import asyncio

from discord.ext import commands
from fakebot import finish, make_bot, settle

USER = commands.BucketType.user


async def slot() -> bool:
    bot = await make_bot()

    @commands.max_concurrency(1, wait=True)
    @bot.command()
    async def work(ctx):
        await bot.body(ctx)

    work.add_check(lambda ctx: bot.tasks.update({ctx.author.id: asyncio.current_task()}) or True)
    for name in (1, 2):
        bot.message('!work', name)
        await settle()
    checks = work.checks
    work.update(help='new')
    work.checks = checks  # update removes them too
    bot.message('!work', 3)
    await settle()
    both = set(bot.running)
    for name in both:
        bot.finish(name)
    await settle()
    print('limit 1, running:', both, '| all done, 2', 'runs' if 2 in bot.running else 'waits forever')
    return both == {1, 3} and not bot.running and not bot.tasks[2].done()


async def cooldown() -> bool:
    bot = await make_bot()

    @commands.cooldown(1, 60, USER)
    @bot.command()
    async def work(ctx):
        bot.order.append(ctx.author.id)

    bot.message('!work', 1)
    await settle()
    work.update(help='new')
    bot.message('!work', 1)
    await settle()
    print('1 per 60 seconds, accepted at once:', bot.order)
    return bot.order == [1, 1]


async def script() -> bool:
    return all([await case() for case in (slot, cooldown)])


finish(script)
