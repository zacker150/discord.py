"""max_concurrency(1, wait=True): newcomers take the slot of whoever was woken, again and again."""

from discord.ext import commands
from fakebot import finish, make_bot, settle


async def script() -> bool:
    bot = await make_bot()

    @bot.command()
    @commands.max_concurrency(1, commands.BucketType.guild, wait=True)
    async def work(ctx):
        await bot.body(ctx)

    for name in (1, 2, 3):  # 1 runs; 2 and 3 wait, in this order
        bot.message('!work', name)
        await settle()
    current = 1
    for newcomer in range(4, 54):
        # The running command ends, and a message arrives in the same event loop iteration.
        bot.finish(current)
        bot.message('!work', newcomer)
        await settle()
        if newcomer not in bot.running:
            break
        current = newcomer
    print('order in which commands ran:', bot.order[:6], '...', bot.order[-2:])
    print('2 and 3 came first and still wait:', 2 not in bot.order and 3 not in bot.order, '| most at once:', bot.most)
    return bot.order == [1, *range(4, 54)] and bot.most == 1


finish(script)
