"""cooldown(1, 60): with a local clock that is ahead of Discord's, asking for the cooldown ends it."""

from unittest.mock import patch

from discord.ext import commands
from fakebot import NOW, finish, make_bot, settle


async def script() -> bool:
    results = []
    for query in ('is_on_cooldown', 'get_cooldown_retry_after', 'reset_cooldown'):
        bot = await make_bot()
        accepted, answers = [], []

        @bot.command()
        @commands.cooldown(1, 60, commands.BucketType.user)
        async def work(ctx):
            accepted.append((ctx.author.id, int(ctx.message.created_at.timestamp() - NOW)))

        @bot.command()
        async def ask(ctx):
            with patch('discord.ext.commands.cooldowns.time.time', return_value=ctx.message.created_at.timestamp() + 2):
                answers.append(getattr(work, query)(ctx))

        bot.message('!work', 1, at=NOW)
        await settle()
        # For reset_cooldown user 2 asks: that must not end the cooldown of user 1.
        bot.message('!ask', 2 if query == 'reset_cooldown' else 1, at=NOW + 59)
        await settle()
        bot.message('!work', 1, at=NOW + 59)
        await settle()
        print(f'{query}: answered {answers[0]}; accepted (user, second): {accepted}; the clocks differ by 2 seconds')
        results.append(accepted == [(1, 0), (1, 59)])
    return all(results)


finish(script)
