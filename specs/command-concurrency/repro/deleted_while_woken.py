"""max_concurrency(1, wait=True): two invocations run at once after somebody had to wait."""

from discord.ext import commands
from fakebot import finish, make_bot, settle


async def script() -> bool:
    bot = await make_bot()

    @bot.command()
    @commands.max_concurrency(1, commands.BucketType.guild, wait=True)
    async def work(ctx):
        await bot.body(ctx)

    bot.message('!work', 1)
    await settle()
    bot.message('!work', 2)  # waits for 1
    await settle()
    bot.finish(1)
    await settle()
    print('after 1 finished, running:', bot.running, 'mapping:', work._max_concurrency._mapping)
    bot.message('!work', 3)  # must wait for 2
    await settle()
    print('after 3 arrived,  running:', bot.running, '(limit 1)')
    return bot.most == 2


finish(script)
