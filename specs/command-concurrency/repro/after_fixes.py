"""What holds with fixes.patch, and not without it.  Run it with a patched library in PYTHONPATH.

The bug scripts only show that their bug is gone.  This one checks what happens instead.
"""

import asyncio

import discord
from discord import app_commands
from discord.ext import commands
from fakebot import NOW, finish, make_bot, settle

B = commands.BucketType


def remember_tasks(bot, command) -> None:
    command.add_check(lambda ctx: bot.tasks.update({ctx.author.id: asyncio.current_task()}) or True)


def child(name):
    return [{'name': name, 'type': 1, 'options': []}]


async def cancelled_waiter() -> bool:
    """Slash version of the case in must_hold.py."""
    bot = await make_bot()

    @bot.hybrid_command()
    @commands.max_concurrency(1, wait=True)
    async def work(ctx):
        await bot.body(ctx)

    remember_tasks(bot, work)
    for name in (1, 2, 3):
        bot.slash('work', name)
        await settle()
    bot.tasks[2].cancel()
    await settle()
    first = set(bot.running)
    bot.finish(1)
    await settle()
    second = set(bot.running)
    bot.finish(3)
    await settle()
    print('cancelled waiter:', first, second, work._max_concurrency._mapping)
    return first == {1} and second == {3} and not work._max_concurrency._mapping


async def separate_instances() -> bool:
    """One app_commands cooldown on every kind of command: shared in a cog instance, not between instances."""
    limited = app_commands.checks.cooldown(1, 60)

    async def used(interaction):
        interaction.client.order.append(interaction.command.qualified_name)

    class Nested(app_commands.Group, name='nested', description='x'):
        @app_commands.command(description='x')
        @limited
        async def child(self, interaction):
            await used(interaction)

    class Tools(commands.Cog):
        __hash__ = None
        group = app_commands.Group(name='group', description='x')
        nested = Nested()

        def __init__(self):
            self.made = app_commands.Command(name='made', description='x', callback=self.for_command)
            self.menu = app_commands.ContextMenu(name='menu', callback=self.for_menu)

        @app_commands.command(description='x')
        @limited
        async def plain(self, interaction):
            await used(interaction)

        @group.command(description='x')
        @limited
        async def child(self, interaction):
            await used(interaction)

        @commands.hybrid_command(description='x')
        @limited
        async def hybrid(self, ctx):
            await used(ctx.interaction)

        @commands.hybrid_group(fallback='main', description='x')
        @limited
        async def bridge(self, ctx):
            await used(ctx.interaction)

        @bridge.command(description='x')
        @limited
        async def part(self, ctx):
            await used(ctx.interaction)

        @limited
        async def for_command(self, interaction):
            await used(interaction)

        @limited
        async def for_menu(self, interaction, user: discord.User):
            await used(interaction)

    class Grouped(commands.GroupCog, group_name='grouped'):
        @app_commands.command(description='x')
        @limited
        async def one(self, interaction):
            await used(interaction)

    routes = [('plain', None), ('group', 'child'), ('nested', 'child'), ('hybrid', None), ('bridge', 'main'),
              ('bridge', 'part'), ('made', None), ('menu', None)]  # fmt: skip
    ok = True
    for cog in (Tools, Grouped):
        for _ in range(2):
            bot = await make_bot()
            instance = cog()
            await bot.add_cog(instance)
            if cog is Tools:
                bot.tree.add_command(instance.made)
                bot.tree.add_command(instance.menu)
            mine = routes if cog is Tools else [('grouped', 'one')]
            # User n starts with route n, and then tries all of them
            for name in range(len(mine)):
                for command, sub in mine[name:] + mine[:name]:
                    bot.slash(command, name + 1, options=child(sub) if sub else (), target=9 if command == 'menu' else None)
                    await settle()
            expected = [f'{command} {sub}' if sub else command for command, sub in mine]
            print('separate instances:', bot.order)
            ok = ok and bot.order == expected
    return ok


async def copies() -> bool:
    """Copies of copies have their own limiters, also if the limiter's class has another constructor."""

    class Limiter(commands.MaxConcurrency):
        def __init__(self):
            super().__init__(1, per=B.guild, wait=False)

    class Tools(commands.Cog):
        @commands.command()
        @commands.cooldown(1, 60)
        @commands.max_concurrency(1)
        async def work(self, ctx): ...

        @commands.command(max_concurrency=Limiter())
        async def own(self, ctx): ...

    first, second = Tools(), Tools()
    work = [Tools.work, first.work, second.work, first.work.copy(), first.work.copy(), first.work.copy().copy()]
    own = [Tools.own, first.own, second.own, first.own.copy()]
    limiters = {id(c._max_concurrency) for c in work + own}
    buckets = {id(c._buckets) for c in work}
    cooldowns = {id(c._buckets._cooldown) for c in work}
    print('copies:', len(work + own), 'commands,', len(limiters), 'limiters,', len(work), 'cooldowns', len(cooldowns))
    return (
        len(limiters) == len(work + own)
        and len(buckets) == len(cooldowns) == len(work)
        and all(type(c._max_concurrency) is Limiter for c in own)
    )


async def update() -> bool:
    """update keeps the limiter, or replaces it if asked to.  Then everybody releases what they acquired."""
    ok = []
    for above in (False, True):
        for replace in (False, True):
            bot = await make_bot()

            async def callback(ctx):
                await bot.body(ctx)

            limit = commands.max_concurrency(1, wait=True)
            if above:
                work = limit(bot.command(name='work')(callback))
            else:
                work = bot.command(name='work')(limit(callback))
            old = work._max_concurrency
            for name in (1, 2):
                bot.message('!work', name)
                await settle()
            new = commands.MaxConcurrency(1, per=B.default, wait=True)
            work.update(help='new', **({'max_concurrency': new} if replace else {}))
            # A decorator below @command takes precedence over arguments, as it always did
            replaced = replace and above
            bot.message('!work', 3)
            await settle()
            seen = [set(bot.running)]
            while bot.running:
                bot.finish(min(bot.running))
                await settle()
                seen.append(set(bot.running))
            print('update:', 'above' if above else 'below', 'replaced' if replaced else 'kept', seen)
            expected = [{1, 3}, {2, 3}, {3}, set()] if replaced else [{1}, {2}, {3}, set()]
            ok.append(
                seen == expected
                and work._max_concurrency is (new if replaced else old)
                and not old._mapping
                and not new._mapping
            )
    return all(ok)


async def exact_expiry() -> bool:
    bot = await make_bot()
    accepted = {'text': [], 'slash': []}

    @bot.command()
    @commands.cooldown(1, 60)
    async def text(ctx):
        accepted['text'].append(int(ctx.message.created_at.timestamp() - NOW))

    @bot.tree.command(description='x')
    @app_commands.checks.cooldown(1, 60, key=None)
    async def slash(interaction):
        accepted['slash'].append(int(interaction.created_at.timestamp() - NOW))

    for at in (0, 60, 60, 60, 61):
        bot.message('!text', 1, at=NOW + at)
        bot.slash('slash', 1, at=NOW + at)
        await settle()
    print('exact expiry:', accepted)
    return accepted == {'text': [0, 60], 'slash': [0, 60]}


async def prepare_fails_late() -> bool:
    """An override of prepare that is cancelled or fails after super().prepare gives the slot back once."""
    seen = []

    class Text(commands.Command):
        async def prepare(self, ctx):
            await super().prepare(ctx)
            await late(ctx)

    class Hybrid(commands.HybridCommand):
        async def prepare(self, ctx):
            await super().prepare(ctx)
            await late(ctx)

    async def late(ctx):
        await inner.invoke(ctx)
        if ctx.author.id == 1:
            raise commands.CommandError('no')
        if ctx.author.id == 2:
            asyncio.current_task().cancel()
            await asyncio.sleep(0)

    bot = await make_bot()

    @bot.command()
    @commands.max_concurrency(1)
    async def inner(ctx): ...

    async def callback(ctx):
        await bot.body(ctx)

    for slash in (False, True):
        cls = Hybrid if slash else Text
        work = cls(commands.max_concurrency(2)(callback), name='work')
        bot.add_command(work)
        # 3 runs all the time, so an extra release would show
        for name in (3, 1, 2, 4, 5):
            bot.slash('work', name) if slash else bot.message('!work', name)
            await settle()
        seen.append(set(bot.running))
        for name in seen[-1]:
            bot.finish(name)
        await settle()
        seen += [work._max_concurrency._mapping, inner._max_concurrency._mapping]
        bot.remove_command('work')
    print('prepare fails late:', seen)
    return seen == [{3, 4}, {}, {}] * 2


async def script() -> bool:
    cases = (cancelled_waiter, separate_instances, copies, update, exact_expiry, prepare_fails_late)
    return all([await case() for case in cases])


finish(script, bug=False)
