"""cooldown(1, 60): a late older message makes the library forget a cooldown that is still running."""

import asyncio

from discord import app_commands
from discord.ext import commands
from fakebot import NOW, finish, make_bot, settle


async def script() -> bool:
    results = []
    for kind in ('ext', 'app'):
        bot = await make_bot()
        accepted, slow = [], asyncio.Event()

        async def check(author, sent):
            if sent == 0:
                await slow.wait()  # for example a database lookup
            return True

        if kind == 'ext':

            @bot.command()
            @commands.cooldown(1, 60, commands.BucketType.user)
            async def work(ctx):
                accepted.append(int(ctx.message.created_at.timestamp() - NOW))

            work.add_check(lambda ctx: check(ctx.author.id, ctx.message.created_at.timestamp() - NOW))

            def send(at):
                bot.message('!work', 1, at=NOW + at)

        else:

            @bot.tree.command(description='x')
            @app_commands.checks.cooldown(1, 60)
            @app_commands.check(lambda i: check(i.user.id, i.created_at.timestamp() - NOW))
            async def work(interaction):
                accepted.append(int(interaction.created_at.timestamp() - NOW))

            def send(at):
                bot.slash('work', 1, at=NOW + at)

        send(0)  # its check is slow
        await settle()
        send(50)  # accepted: the cooldown runs until 110
        await settle()
        slow.set()  # the message from second 0 is refused now, at second 50
        await settle()
        send(61)  # 11 seconds after an accepted use
        await settle()
        print(f'{kind}: accepted messages were sent at seconds {accepted}, one use per 60 seconds is allowed')
        results.append(accepted == [50, 61])
    return all(results)


finish(script)
