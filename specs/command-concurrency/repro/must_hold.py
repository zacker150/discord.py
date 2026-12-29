"""Not a bug: things that work today and must still work after the fixes."""

import asyncio

from discord import app_commands
from discord.ext import commands
from fakebot import GUILD, NOW, finish, make_bot, settle

B = commands.BucketType


async def nested() -> bool:
    """Hooks and callbacks may invoke other limited commands with the same context."""
    bot = await make_bot()
    seen = []

    @bot.command()
    @commands.max_concurrency(1, B.user)
    async def inner(ctx):
        seen.append('inner')

    @bot.command()
    @commands.max_concurrency(1, B.guild)
    async def outer(ctx):
        seen.append('outer')
        await inner.invoke(ctx)

    @outer.before_invoke
    async def before(ctx):
        await inner.invoke(ctx)
        if ctx.author.id == 1:
            raise commands.CommandError('no')

    for name in (1, 2, 3):
        bot.message('!outer', name)
        await settle()
    left = [c._max_concurrency._mapping for c in (inner, outer)]
    print('nested:', seen, 'slots left behind:', left)
    return len(seen) == 7 and left == [{}, {}]


async def public_methods() -> bool:
    """MaxConcurrency.acquire and release take a message."""
    bot = await make_bot()
    bot.message('hello', 1)
    message = bot.cached_messages[0]
    limiter = commands.MaxConcurrency(1, per=B.guild, wait=False)
    ok = await limiter.acquire(message) is None and set(limiter._mapping) == {GUILD}
    try:
        await limiter.acquire(message=message)
        ok = False
    except commands.MaxConcurrencyReached:
        pass
    ok = ok and await limiter.release(message) is None and not limiter._mapping
    print('public acquire and release:', ok)
    return ok


async def no_cooldown() -> bool:
    """A dynamic cooldown of None means no cooldown, also if an entry exists meanwhile."""
    bot = await make_bot()
    accepted = []

    async def factory(interaction):
        await asyncio.sleep(0)
        at = int(interaction.created_at.timestamp() - NOW)
        return app_commands.Cooldown(1, 60) if at == 0 else None

    @bot.tree.command(description='x')
    @app_commands.checks.dynamic_cooldown(factory)
    async def work(interaction):
        accepted.append(int(interaction.created_at.timestamp() - NOW))

    bot.slash('work', 1, at=NOW)
    bot.slash('work', 1, at=NOW + 1)
    await settle()
    print('factory returned None for second 1, accepted:', accepted)
    return accepted == [0, 1]


async def script() -> bool:
    return all([await case() for case in (nested, public_methods, no_cooldown)])


finish(script, bug=False)
