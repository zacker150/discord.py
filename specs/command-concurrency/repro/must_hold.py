"""Not a bug: things that work today and must still work after the fixes."""

import asyncio
import gc
import weakref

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


async def prepare_overrides() -> bool:
    """An override of prepare can invoke another command, or run super().prepare in another task."""
    bot = await make_bot()
    seen = []

    class Nested(commands.Command):
        async def prepare(self, ctx):
            await asyncio.wait_for(super().prepare(ctx), 5)
            await inner.invoke(ctx)

    @bot.command()
    @commands.max_concurrency(1)
    async def inner(ctx):
        seen.append('inner')

    @bot.command(cls=Nested)
    @commands.max_concurrency(1)
    async def outer(ctx):
        seen.append(ctx.author.id)

    for name in (1, 2):
        bot.message('!outer', name)
        await settle()
    left = [c._max_concurrency._mapping for c in (inner, outer)]
    print('prepare overrides:', seen, 'slots left behind:', left)
    return seen == ['inner', 1, 'inner', 2] and left == [{}, {}]


async def cancelled_waiter() -> bool:
    """A waiter that is cancelled before its turn has no slot, so it gives none away."""
    bot = await make_bot()

    @bot.command()
    @commands.max_concurrency(1, wait=True)
    async def work(ctx):
        await bot.body(ctx)

    work.add_check(lambda ctx: bot.tasks.update({ctx.author.id: asyncio.current_task()}) or True)
    for name in (1, 2, 3):
        bot.message('!work', name)
        await settle()
    bot.tasks[2].cancel()
    await settle()
    bot.message('!work', 4)
    await settle()
    first = set(bot.running)
    bot.finish(1)
    await settle()
    second = set(bot.running)
    bot.finish(3)
    await settle()
    bot.finish(4)
    await settle()
    print('cancelled waiter:', first, second, bot.order, 'most at once', bot.most, work._max_concurrency._mapping)
    return first == {1} and second == {3} and bot.order == [1, 3, 4] and not work._max_concurrency._mapping


async def own_limiter() -> bool:
    """A subclass of MaxConcurrency can override acquire and release."""
    bot = await make_bot()
    calls = []

    class Limiter(commands.MaxConcurrency):
        async def acquire(self, message):
            calls.append('acquire')
            await super().acquire(message)

        async def release(self, message):
            calls.append('release')
            await super().release(message)

    class Closed(commands.MaxConcurrency):
        async def acquire(self, message):
            raise commands.MaxConcurrencyReached(self.number, self.per)

        async def release(self, message):
            calls.append('wrong')

    @bot.command(max_concurrency=Limiter(1, per=B.guild, wait=False))
    async def work(ctx):
        calls.append('body')

    @bot.command(max_concurrency=Closed(1, per=B.guild, wait=False))
    async def closed(ctx):
        calls.append('wrong')

    bot.message('!work', 1)
    bot.message('!closed', 1)
    await settle()
    print('own limiter:', calls, bot.errors)
    return calls == ['acquire', 'body', 'release'] and len(bot.errors) == 1 and not work._max_concurrency._mapping


async def shared_on_purpose() -> bool:
    """Commands that were given the same cooldown object share it, in a cog too."""
    limited, limited_outside = app_commands.checks.cooldown(1, 60), app_commands.checks.cooldown(1, 60)
    both = commands.CooldownMapping.from_cooldown(1, 60, B.user)
    attrs = {'cooldown': commands.CooldownMapping.from_cooldown(1, 60, B.user)}

    class Arguments(commands.Cog):
        @commands.command(cooldown=both)
        async def first(self, ctx):
            ctx.bot.order.append('first')

        @commands.command(cooldown=both)
        async def second(self, ctx):
            ctx.bot.order.append('second')

    class Attributes(commands.Cog, command_attrs=attrs):
        @commands.command()
        async def first(self, ctx):
            ctx.bot.order.append('first')

        @commands.command()
        async def second(self, ctx):
            ctx.bot.order.append('second')

        @commands.command(cooldown=None)
        async def third(self, ctx):
            ctx.bot.order.append('third')

    class Slash(commands.Cog):
        group = app_commands.Group(name='group', description='x')

        @app_commands.command(description='x')
        @limited
        async def first(self, interaction):
            interaction.client.order.append('first')

        @group.command(description='x')
        @limited
        async def second(self, interaction):
            interaction.client.order.append('second')

    result = []
    for cog in (Arguments, Attributes):
        bot = await make_bot()
        await bot.add_cog(cog())
        for name in ('first', 'second', 'third', 'third'):
            bot.message('!' + name, 1)
            await settle()
        result.append(bot.order)

    bot = await make_bot()
    await bot.add_cog(Slash())
    bot.slash('first', 1)
    await settle()
    bot.slash('group', 1, options=[{'name': 'second', 'type': 1, 'options': []}])
    await settle()
    result.append(bot.order)

    bot = await make_bot()
    for name in ('first', 'second'):

        @bot.tree.command(name=name, description='x')
        @limited_outside
        async def work(interaction):
            bot.order.append(interaction.command.name)

        bot.slash(name, 1)
        await settle()
    result.append(bot.order)
    print('shared on purpose:', result)
    return result == [['first'], ['first', 'third', 'third'], ['first'], ['first']]


async def cogs_are_freed() -> bool:
    """A cooldown does not keep a removed cog in memory."""

    class Tools(commands.Cog):
        @app_commands.command(description='x')
        @app_commands.checks.cooldown(1, 60)
        async def work(self, interaction):
            interaction.client.order.append(interaction.user.id)

    bot = await make_bot()
    cogs = []
    for name in range(1, 6):
        await bot.add_cog(Tools())
        cogs.append(weakref.ref(bot.get_cog('Tools')))
        bot.slash('work', name)
        await settle()
        await bot.remove_cog('Tools')
    gc.collect()
    alive = sum(cog() is not None for cog in cogs)
    print('removed cogs still in memory:', alive, 'of', len(bot.order))
    return alive == 0 and len(bot.order) == 5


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
    cases = (
        nested, prepare_overrides, cancelled_waiter, own_limiter, shared_on_purpose, cogs_are_freed, public_methods, no_cooldown,
    )  # fmt: skip
    return all([await case() for case in cases])


finish(script, bug=False)
