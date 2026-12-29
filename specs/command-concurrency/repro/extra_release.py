"""A slash invocation of a hybrid command that fails before its callback releases a slot it does not hold."""

from discord.ext import commands
from fakebot import finish, make_bot, settle


async def script() -> bool:
    results = []
    for reason in ('refused', 'check', 'before_invoke'):
        bot = await make_bot()

        @bot.hybrid_command()
        @commands.max_concurrency(1 if reason != 'before_invoke' else 2, commands.BucketType.guild)
        async def work(ctx):
            await bot.body(ctx)

        if reason == 'check':
            work.add_check(lambda ctx: ctx.author.id != 2)

        @work.before_invoke
        async def before(ctx):
            if reason == 'before_invoke' and ctx.author.id == 2:
                raise commands.CommandError('no')

        limit = work._max_concurrency.number
        bot.slash('work', 1)
        await settle()
        bot.slash('work', 2)  # fails and must not change anything
        await settle()
        for name in (3, 4):
            bot.slash('work', name)
            await settle()
        print(f'{reason:14} running {bot.running} limit {limit} error {bot.errors[0][1]!r}')
        results.append(len(bot.running) > limit)
    return all(results)


finish(script)
