"""The key is computed again at release.  If it changed, the slot is lost, or somebody else's slot is released."""

import asyncio

from discord.ext import commands
from fakebot import CATEGORY_B, CHANNEL, GUILD, THREAD, finish, make_bot, settle, text_channel

B = commands.BucketType


def add(bot, per, wait=False):
    @bot.command()
    @commands.max_concurrency(1, per, wait=wait)
    async def work(ctx):
        await bot.body(ctx)

    return work


async def role_changes() -> bool:
    bot = await make_bot({1: [101], 2: [101]})
    add(bot, B.role)
    bot.message('!work', 1)
    await settle()
    bot.change_roles(1, [101, 102])
    bot.finish(1)
    await settle()
    bot.message('!work', 2)
    await settle()
    print('role changes:     running', bot.running, 'errors', bot.errors)
    return not bot.running and isinstance(bot.errors[-1][1], commands.MaxConcurrencyReached)


async def waits_forever() -> bool:
    bot = await make_bot({1: [101], 2: [101]})
    work = add(bot, B.role, wait=True)
    work.add_check(lambda ctx: bot.tasks.update({ctx.author.id: asyncio.current_task()}) or True)
    bot.message('!work', 1)
    await settle()
    bot.message('!work', 2)
    await settle()
    bot.change_roles(1, [101, 102])
    bot.finish(1)
    await settle()
    print('wait=True:        running', bot.running, '| 2', 'runs' if 2 in bot.running else 'waits forever')
    return not bot.running and not bot.tasks[2].done()


async def frees_a_foreign_slot() -> bool:
    bot = await make_bot({1: [101], 2: [102], 3: [102]})
    add(bot, B.role)
    bot.message('!work', 1)
    bot.message('!work', 2)
    await settle()
    bot.change_roles(1, [101, 102])
    bot.finish(1)  # releases the slot of 2
    await settle()
    bot.message('!work', 3)
    await settle()
    print('foreign slot:     running', bot.running, 'both have top role 102, limit 1')
    return bot.running == {2, 3}


async def category_changes() -> bool:
    bot = await make_bot()
    work = add(bot, B.category)
    bot.message('!work', 1)
    await settle()
    bot._connection.parse_channel_update({**text_channel(CATEGORY_B), 'guild_id': str(GUILD)})
    bot.finish(1)
    await settle()
    print('category changes: running', bot.running, 'mapping', work._max_concurrency._mapping)
    return not bot.running and len(work._max_concurrency._mapping) == 1


async def key_raises() -> bool:
    bot = await make_bot()
    work = add(bot, B.category)
    bot.message('!work', 1, channel=THREAD)
    await settle()
    bot.get_guild(GUILD)._channels.pop(CHANNEL)  # the parent channel is not cached any more
    bot.finish(1)
    await settle()
    print('key raises:       running', bot.running, 'mapping', work._max_concurrency._mapping)
    return not bot.running and len(work._max_concurrency._mapping) == 1


async def script() -> bool:
    return all([await case() for case in (role_changes, waits_forever, frees_a_foreign_slot, category_changes, key_raises)])


finish(script)
