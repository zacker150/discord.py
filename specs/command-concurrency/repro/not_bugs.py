"""Facts behind the README section "Looked like bugs, but aren't"."""

import asyncio

from discord.ext import commands
from fakebot import NOW, finish, make_bot, settle

B = commands.BucketType


class Tools(commands.Cog):
    @commands.command()
    @commands.max_concurrency(1, B.guild)
    async def below(self, ctx): ...

    @commands.max_concurrency(1, B.guild)
    @commands.command()
    async def above(self, ctx): ...

    @commands.hybrid_group(fallback='main')
    @commands.max_concurrency(1, B.guild)
    async def tools(self, ctx): ...

    @tools.command()
    @commands.max_concurrency(1, B.guild)
    async def sub(self, ctx): ...

    @commands.max_concurrency(1, B.guild)
    @tools.command()
    async def subabove(self, ctx): ...


async def script() -> bool:
    ok = []
    a, b = Tools(), Tools()
    ok.append(a.below._max_concurrency is b.below._max_concurrency)
    ok.append(a.above._max_concurrency is not b.above._max_concurrency)
    print('two instances of a cog share a limit set below @command:', ok[0], '| above @command:', not ok[1])
    for cog in (a, b):
        group = cog.tools.app_command
        for name, text in (('main', cog.tools), ('sub', cog.sub), ('subabove', cog.subabove)):
            ok.append(group.get_command(name).wrapped is text)
    print('text and slash use the same command object, so the same limit:', all(ok[2:]))

    bot = await make_bot()

    @bot.command()
    @commands.cooldown(1, 60, B.guild)
    @commands.max_concurrency(1, B.guild, wait=True)
    async def work(ctx):
        await bot.body(ctx)

    bot.message('!work', 1, at=NOW)
    await settle()
    bot.message('!work', 2, at=NOW + 1)
    await settle()
    bot.finish(1)
    await settle()
    print('sent during the cooldown, handled after waiting:', repr(bot.errors[0][1]))
    ok.append(isinstance(bot.errors[0][1], commands.CommandOnCooldown))

    # Cancelling a woken waiter passes the wake-up on to the next one.
    bot = await make_bot()

    @bot.command(name='work')
    @commands.max_concurrency(1, B.guild, wait=True)
    async def work2(ctx):
        await bot.body(ctx)

    work2.add_check(lambda ctx: bot.tasks.update({ctx.author.id: asyncio.current_task()}) or True)
    for name in (1, 2, 3):
        bot.message('!work', name)
        await settle()
    bot.finish(1)
    asyncio.get_running_loop().call_soon(bot.tasks[2].cancel)
    await settle()
    print('1 finished, 2 was woken and cancelled at once, running:', bot.running)
    ok.append(bot.running == {3})
    return all(ok)


finish(script)
