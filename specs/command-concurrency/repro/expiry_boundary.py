"""cooldown(1, 60): messages sent exactly when the cooldown ends are all accepted."""

from discord.ext import commands
from fakebot import NOW, finish, make_bot, settle


async def script() -> bool:
    bot = await make_bot()
    accepted = []

    @bot.command()
    @commands.cooldown(1, 60, commands.BucketType.guild)
    async def work(ctx):
        accepted.append(int(ctx.message.created_at.timestamp() - NOW))

    for author, at in enumerate((0, 59, 60, 60, 60, 61), 1):
        bot.message('!work', author, at=NOW + at)
        await settle()
    print('accepted messages were sent at seconds', accepted)
    return accepted == [0, 60, 60, 60, 61]


finish(script)
