"""An override of prepare that fails after super().prepare(ctx) keeps the slot forever."""

import asyncio

from discord.ext import commands
from fakebot import finish, make_bot, settle


class Command(commands.Command):
    async def prepare(self, ctx) -> None:
        await super().prepare(ctx)
        if ctx.author.id == 1:
            await asyncio.sleep(0)  # for example, load something from a database
            raise commands.CommandError('no')
        if ctx.author.id == 2:
            asyncio.current_task().cancel()
            await asyncio.sleep(0)


async def script() -> bool:
    lost = []
    for name in (1, 2):
        bot = await make_bot()

        @bot.command(cls=Command)
        @commands.max_concurrency(1)
        async def work(ctx):
            bot.order.append(ctx.author.id)

        for author in (name, 3):
            bot.message('!work', author)
            await settle()
        print('fails' if name == 1 else 'is cancelled', '| ran:', bot.order, '| left:', work._max_concurrency._mapping)
        lost.append(not bot.order and isinstance(bot.errors[-1][1], commands.MaxConcurrencyReached))
    return all(lost)


finish(script)
