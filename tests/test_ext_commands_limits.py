"""max_concurrency and cooldowns, of ext.commands and of app_commands."""

from __future__ import annotations

import asyncio
import gc
import weakref
from unittest.mock import patch

import discord
from discord import app_commands
from discord.ext import commands
from discord.ext.commands.core import hooked_wrapped_callback
import pytest
import pytest_asyncio

from fake_discord import (
    CATEGORY_B,
    CHANNEL,
    GUILD,
    HIGH_ROLE,
    LOW_ROLE,
    NOW,
    THREAD,
    FakeBot,
    message_data,
    seconds,
    settle,
)

BucketType = commands.BucketType


def slots(command):
    """The keys that a limiter keeps a semaphore for. Empty if nobody uses the command."""
    return command._max_concurrency._mapping


async def invoke(bot, kind, name, user, **kwargs):
    if kind == 'slash':
        bot.slash(name, user, **kwargs)
    else:
        bot.message('!' + name, user, **kwargs)
    await settle()


async def end(bot, user):
    bot.finish(user)
    await settle()


async def make_context(bot, name, user):
    """A context for code that calls prepare itself."""
    data = message_data('!' + name, user)
    return await bot.get_context(discord.Message(state=bot._connection, channel=bot.get_channel(CHANNEL), data=data))


@pytest_asyncio.fixture(autouse=True)
async def finish_commands(monkeypatch):
    """End the commands that a test left running or waiting, also if it failed. Then no slot may be taken."""
    bots = []
    create = FakeBot.create

    async def create_and_remember(*args):
        bots.append(await create(*args))
        return bots[-1]

    monkeypatch.setattr(FakeBot, 'create', create_and_remember)
    others = asyncio.all_tasks()
    yield
    for bot in bots:
        bot.finish_all()
    tasks = asyncio.all_tasks() - others - {asyncio.current_task()}
    stuck = []
    if tasks:
        _, stuck = await asyncio.wait(tasks, timeout=1)
        for task in stuck:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert not stuck
    for bot in bots:
        for command in bot.walk_commands():
            if command._max_concurrency is not None:
                assert slots(command) == {}, command


text_and_slash = pytest.mark.parametrize('kind', ['text', 'slash'])


class OldInvoke(commands.Command):
    """Overrides invoke in the way the library itself used to do it."""

    async def invoke(self, ctx):
        await self.prepare(ctx)
        ctx.invoked_subcommand = None
        ctx.subcommand_passed = None
        injected = hooked_wrapped_callback(self, ctx, self.callback)
        await injected(*ctx.args, **ctx.kwargs)


# max_concurrency


@pytest.mark.asyncio
async def test_limit_holds_after_somebody_waited():
    bot = await FakeBot.create()

    @bot.command()
    @commands.max_concurrency(1, BucketType.guild, wait=True)
    async def work(ctx):
        await bot.body(ctx)

    await invoke(bot, 'text', 'work', 1)
    await invoke(bot, 'text', 'work', 2)
    await end(bot, 1)
    assert bot.running == {2}
    await invoke(bot, 'text', 'work', 3)
    assert bot.running == {2}
    await end(bot, 2)
    assert bot.running == {3}
    await end(bot, 3)
    assert slots(work) == {}


@pytest.mark.asyncio
async def test_waiting_commands_run_in_order_although_new_ones_arrive():
    bot = await FakeBot.create()

    @bot.command()
    @commands.max_concurrency(1, wait=True)
    async def work(ctx):
        await bot.body(ctx)

    for user in (1, 2, 3):
        await invoke(bot, 'text', 'work', user)
    for user in range(4, 20):
        # A command ends, and a message arrives in the same iteration of the event loop
        bot.finish(user - 3)
        await invoke(bot, 'text', 'work', user)
    assert bot.order == list(range(1, 18))
    for user in (17, 18, 19):
        await end(bot, user)
    assert bot.order == list(range(1, 20))
    assert bot.most == 1
    assert slots(work) == {}


@pytest.mark.parametrize('reason', ['refused', 'check', 'before_invoke'])
@text_and_slash
@pytest.mark.asyncio
async def test_failed_invocation_does_not_free_a_slot(kind, reason):
    bot = await FakeBot.create()

    @bot.hybrid_command()
    @commands.max_concurrency(2)
    async def work(ctx):
        await bot.body(ctx)

    @work.before_invoke
    async def before(ctx):
        if reason == 'before_invoke' and ctx.author.id == 3:
            raise commands.CommandError

    if reason == 'check':
        work.add_check(lambda ctx: ctx.author.id != 3)

    first = (1, 2) if reason == 'refused' else (1,)
    for user in (*first, 3, 4, 5):
        await invoke(bot, kind, 'work', user)
    assert bot.most == 2
    assert bot.errors[0][0] == 3
    for user in list(bot.running):
        await end(bot, user)
    assert slots(work) == {}


@pytest.mark.parametrize('cls', [commands.Command, OldInvoke])
@pytest.mark.parametrize('wait', [False, True])
@pytest.mark.asyncio
async def test_slot_is_given_back_after_the_top_role_changed(wait, cls):
    bot = await FakeBot.create({1: [LOW_ROLE], 2: [LOW_ROLE], 3: [HIGH_ROLE], 4: [HIGH_ROLE]})

    @bot.command(cls=cls)
    @commands.max_concurrency(1, BucketType.role, wait=wait)
    async def work(ctx):
        await bot.body(ctx)

    await invoke(bot, 'text', 'work', 1)
    await invoke(bot, 'text', 'work', 3)
    if wait:
        await invoke(bot, 'text', 'work', 2)
    bot.change_roles(1, [LOW_ROLE, HIGH_ROLE])
    await end(bot, 1)
    if not wait:
        await invoke(bot, 'text', 'work', 2)
    # The slot of 3, who has the new role of 1, is still taken
    await invoke(bot, 'text', 'work', 4)
    assert bot.running == {2, 3}


@pytest.mark.parametrize('change', ['moved', 'deleted'])
@pytest.mark.asyncio
async def test_slot_is_given_back_after_the_channel_changed(change):
    bot = await FakeBot.create()

    @bot.command()
    @commands.max_concurrency(1, BucketType.category)
    async def work(ctx):
        await bot.body(ctx)

    if change == 'moved':
        await invoke(bot, 'text', 'work', 1)
        bot.move_channel(CATEGORY_B)
    else:
        # A thread has no category without its parent
        await invoke(bot, 'text', 'work', 1, channel=THREAD)
        bot.delete_channel()
    await end(bot, 1)
    assert slots(work) == {}


@text_and_slash
@pytest.mark.asyncio
async def test_prepare_override_that_fails_gives_the_slot_back(kind):
    class Late(commands.HybridCommand):
        async def prepare(self, ctx):
            await super().prepare(ctx)
            await inner.invoke(ctx)
            if ctx.author.id == 2:
                raise commands.CommandError
            if ctx.author.id == 3:
                asyncio.current_task().cancel()
                await asyncio.sleep(0)

    bot = await FakeBot.create()

    @bot.command()
    @commands.max_concurrency(1)
    async def inner(ctx):
        ...

    @commands.max_concurrency(2)
    async def work(ctx):
        await bot.body(ctx)

    command = Late(work, name='work')
    bot.add_command(command)
    # 1 runs all the time, so it would be noticed if a slot were given back twice
    for user in (1, 2, 3, 4, 5):
        await invoke(bot, kind, 'work', user)
    assert bot.running == {1, 4}
    for user in (1, 4):
        await end(bot, user)
    assert slots(command) == slots(inner) == {}


@pytest.mark.asyncio
async def test_prepare_override_of_a_group_that_fails_gives_the_slot_back():
    class Late(commands.Group):
        async def prepare(self, ctx):
            await super().prepare(ctx)
            if ctx.author.id == 1:
                raise commands.CommandError
            if ctx.author.id == 2:
                asyncio.current_task().cancel()
                await asyncio.sleep(0)

    bot = await FakeBot.create()

    @bot.group(cls=Late)
    @commands.max_concurrency(1)
    async def work(ctx):
        bot.order.append(ctx.author.id)

    @work.command()
    async def child(ctx):
        # The group has given its slot back before its subcommand starts
        assert slots(work) == {}
        await bot.body(ctx)

    for user in (1, 2, 3, 4):
        await invoke(bot, 'text', 'work child', user)
    assert bot.running == {3, 4}
    assert [user for user, _ in bot.errors] == [1]
    for user in (3, 4):
        await end(bot, user)
    assert slots(work) == {}


@pytest.mark.asyncio
async def test_prepare_override_may_use_another_task():
    class Nested(commands.Command):
        async def prepare(self, ctx):
            await asyncio.wait_for(super().prepare(ctx), 5)

    bot = await FakeBot.create()

    @bot.command(cls=Nested)
    @commands.max_concurrency(1)
    async def work(ctx):
        bot.order.append(ctx.author.id)

    for user in (1, 2):
        await invoke(bot, 'text', 'work', user)
    assert bot.order == [1, 2]
    assert slots(work) == {}


@pytest.mark.asyncio
async def test_prepare_override_may_try_again():
    class Patient(commands.Command):
        async def prepare(self, ctx):
            try:
                await super().prepare(ctx)
            except commands.MaxConcurrencyReached:
                await end(bot, 1)
                await super().prepare(ctx)

    bot = await FakeBot.create()

    @bot.command(cls=Patient)
    @commands.max_concurrency(1)
    async def work(ctx):
        await bot.body(ctx)

    await invoke(bot, 'text', 'work', 1)
    bot.message('!work', 2)
    for _ in range(3):
        await settle()
    assert bot.running == {2}
    await end(bot, 2)
    assert slots(work) == {}


@pytest.mark.asyncio
async def test_hooks_and_callbacks_may_invoke_other_commands():
    bot = await FakeBot.create()

    @bot.command()
    @commands.max_concurrency(1)
    async def inner(ctx):
        bot.order.append('inner')

    @bot.command()
    @commands.max_concurrency(1)
    async def outer(ctx):
        bot.order.append('outer')
        await inner.invoke(ctx)

    @outer.before_invoke
    async def before(ctx):
        await inner.invoke(ctx)
        if ctx.author.id == 1:
            raise commands.CommandError

    for user in (1, 2):
        await invoke(bot, 'text', 'outer', user)
    assert bot.order == ['inner', 'inner', 'outer', 'inner']
    assert slots(inner) == slots(outer) == {}


@pytest.mark.parametrize('place', ['check', 'task of a check', 'override of prepare'])
@text_and_slash
@pytest.mark.asyncio
async def test_prepare_for_somebody_else_takes_a_slot_of_its_own(kind, place):
    bot = await FakeBot.create()
    others = []

    async def prepare_for_user_2():
        if not others:
            others.append(await make_context(bot, 'work', 2))
            await command.prepare(others[0])

    class Early(commands.HybridCommand):
        async def prepare(self, ctx):
            if place == 'override of prepare':
                await prepare_for_user_2()
            await super().prepare(ctx)

    @commands.max_concurrency(1, BucketType.user)
    async def work(ctx):
        await bot.body(ctx)

    command = Early(work, name='work')
    bot.add_command(command)

    @command.add_check
    async def check(ctx):
        if place == 'check':
            await prepare_for_user_2()
        elif place == 'task of a check':
            await asyncio.create_task(prepare_for_user_2())
        return True

    await invoke(bot, kind, 'work', 1)
    assert sorted(slots(command)) == [1, 2]
    await end(bot, 1)
    assert sorted(slots(command)) == [2]
    await command._max_concurrency.release(others[0])
    assert slots(command) == {}
    await invoke(bot, kind, 'work', 1)
    assert bot.running == {1}
    await end(bot, 1)


@pytest.mark.parametrize('same_context', [False, True])
@pytest.mark.asyncio
async def test_prepare_during_after_hooks_takes_a_slot_of_its_own(same_context):
    bot = await FakeBot.create()
    after_hooks_run = asyncio.Event()
    tasks = []

    @bot.command()
    @commands.max_concurrency(1, BucketType.user)
    async def work(ctx):
        await bot.body(ctx)

    async def prepare_later(ctx):
        await after_hooks_run.wait()
        await work.prepare(ctx)

    @work.before_invoke
    async def before(ctx):
        if not tasks:
            other = ctx if same_context else await make_context(bot, 'work', 2)
            tasks.append(asyncio.create_task(prepare_later(other)))
            tasks.append(other)

    @work.after_invoke
    async def after(ctx):
        after_hooks_run.set()
        await tasks[0]

    await invoke(bot, 'text', 'work', 1)
    await end(bot, 1)
    # The task holds a slot although the command has ended
    assert list(slots(work)) == [1 if same_context else 2]
    await work._max_concurrency.release(tasks[1])
    assert slots(work) == {}


@pytest.mark.parametrize('same_context', [False, True])
@text_and_slash
@pytest.mark.asyncio
async def test_failed_prepare_inside_prepare_keeps_the_outer_slot(kind, same_context):
    bot = await FakeBot.create()
    dry_run = False

    @bot.hybrid_command()
    @commands.max_concurrency(2)
    async def work(ctx):
        await bot.body(ctx)

    @work.before_invoke
    async def before(ctx):
        nonlocal dry_run
        if dry_run:
            raise commands.CommandError
        if ctx.author.id == 1:
            other = ctx if same_context else await bot.get_context(ctx.interaction or ctx.message)
            dry_run = True
            with pytest.raises(commands.CommandError):
                await work.prepare(other)
            dry_run = False

    for user in (1, 2, 3):
        await invoke(bot, kind, 'work', user)
    assert bot.running == {1, 2}
    assert bot.error_types == [commands.MaxConcurrencyReached]
    for user in (1, 2):
        await end(bot, user)
    assert slots(work) == {}


@pytest.mark.asyncio
async def test_invoke_override_that_does_not_know_about_invocations():
    bot = await FakeBot.create()

    @bot.command(cls=OldInvoke)
    @commands.max_concurrency(1)
    async def work(ctx):
        await bot.body(ctx)

    for user in (1, 2):
        await invoke(bot, 'text', 'work', user)
    assert bot.running == {1}
    assert bot.error_types == [commands.MaxConcurrencyReached]
    await end(bot, 1)
    assert slots(work) == {}
    await invoke(bot, 'text', 'work', 3)
    assert bot.running == {3}


@text_and_slash
@pytest.mark.asyncio
async def test_cancelled_waiter_gives_no_slot_away(kind):
    bot = await FakeBot.create()

    @bot.hybrid_command()
    @commands.max_concurrency(1, wait=True)
    async def work(ctx):
        await bot.body(ctx)

    bot.remember_tasks(work)
    for user in (1, 2, 3):
        await invoke(bot, kind, 'work', user)
    bot.tasks[2].cancel()
    await settle()
    await invoke(bot, kind, 'work', 4)
    assert bot.running == {1}
    for user in (1, 3, 4):
        await end(bot, user)
    assert bot.order == [1, 3, 4]
    assert bot.most == 1
    assert slots(work) == {}


@text_and_slash
@pytest.mark.asyncio
async def test_waiter_that_is_cancelled_after_its_turn_came_passes_the_slot_on(kind):
    bot = await FakeBot.create()

    @bot.hybrid_command()
    @commands.max_concurrency(1, wait=True)
    async def work(ctx):
        await bot.body(ctx)

    bot.remember_tasks(work)
    for user in (1, 2, 3):
        await invoke(bot, kind, 'work', user)
    bot.finish(1)
    # Runs after the slot was given to 2, and before 2 runs
    asyncio.get_running_loop().call_soon(bot.tasks[2].cancel)
    await settle()
    assert bot.running == {3}
    await end(bot, 3)
    assert slots(work) == {}


@pytest.mark.asyncio
async def test_cancelled_waiters_leave_nothing_behind():
    bot = await FakeBot.create()

    @bot.command()
    @commands.max_concurrency(1, BucketType.guild, wait=True)
    async def work(ctx):
        await bot.body(ctx)

    bot.remember_tasks(work)
    for user in (1, 2, 3):
        await invoke(bot, 'text', 'work', user)
    bot.finish(1)
    asyncio.get_running_loop().call_soon(lambda: [bot.tasks[user].cancel() for user in (2, 3)])
    await settle()
    assert bot.order == [1]
    assert slots(work) == {}

    await invoke(bot, 'text', 'work', 1)
    for user in range(2, 12):
        await invoke(bot, 'text', 'work', user)
        bot.tasks[user].cancel()
        await settle()
    assert len(slots(work)[GUILD]._waiters) == 0


@pytest.mark.asyncio
async def test_limiter_accepts_messages():
    bot = await FakeBot.create()
    bot.message('hello', 1)
    message = bot.cached_messages[0]
    limiter = commands.MaxConcurrency(1, per=BucketType.guild, wait=False)
    await limiter.acquire(message)
    with pytest.raises(commands.MaxConcurrencyReached):
        await limiter.acquire(message)
    await limiter.release(message)
    await limiter.acquire(message)
    await limiter.release(message)
    assert limiter._mapping == {}


@pytest.mark.asyncio
async def test_limiter_subclass_can_override_acquire_and_release():
    calls = []

    class Limiter(commands.MaxConcurrency):
        async def acquire(self, message):
            calls.append('acquire')
            if message.author.id == 2:
                raise commands.MaxConcurrencyReached(self.number, self.per)
            await super().acquire(message)

        async def release(self, message):
            calls.append('release')
            await super().release(message)

    bot = await FakeBot.create()

    @bot.command(max_concurrency=Limiter(1, per=BucketType.default, wait=False))
    async def work(ctx):
        calls.append('body')

    for user in (1, 2):
        await invoke(bot, 'text', 'work', user)
    assert calls == ['acquire', 'body', 'release', 'acquire']
    assert slots(work) == {}


# Command.update


@pytest.mark.parametrize('above', [False, True])
@pytest.mark.asyncio
async def test_update_keeps_the_limits(above):
    bot = await FakeBot.create()

    async def callback(ctx):
        await bot.body(ctx)

    def limit(x):
        return commands.cooldown(1, 60, BucketType.user)(commands.max_concurrency(1, wait=True)(x))

    work = limit(bot.command(name='work')(callback)) if above else bot.command(name='work')(limit(callback))
    for user in (1, 2):
        await invoke(bot, 'text', 'work', user)
    work.update(help='new')
    assert work.help == 'new'
    await invoke(bot, 'text', 'work', 3)
    assert bot.running == {1}
    for user in (1, 2, 3):
        await end(bot, user)
    assert bot.order == [1, 2, 3]
    assert slots(work) == {}
    await invoke(bot, 'text', 'work', 1)
    assert bot.error_types == [commands.CommandOnCooldown]


@pytest.mark.asyncio
async def test_update_can_replace_the_limits():
    bot = await FakeBot.create()

    @commands.max_concurrency(1, wait=True)
    @commands.cooldown(1, 60, BucketType.user)
    @bot.command()
    async def work(ctx):
        await bot.body(ctx)

    old = work._max_concurrency
    for user in (1, 2):
        await invoke(bot, 'text', 'work', user)
    work.update(max_concurrency=commands.MaxConcurrency(1, per=BucketType.default, wait=False), cooldown=None)
    await invoke(bot, 'text', 'work', 3)
    # 1 has the old slot, and 2 gets it
    assert bot.running == {1, 3}
    await end(bot, 1)
    assert bot.running == {2, 3}
    await invoke(bot, 'text', 'work', 4)
    assert bot.error_types == [commands.MaxConcurrencyReached]
    for user in (2, 3):
        await end(bot, user)
    assert old._mapping == slots(work) == {}
    await invoke(bot, 'text', 'work', 1)
    assert bot.running == {1}


# Copies, for example for each instance of a cog


class Limited(commands.Cog):
    @commands.command()
    @commands.max_concurrency(1)
    async def slot_below(self, ctx):
        await ctx.bot.body(ctx)

    @commands.max_concurrency(1)
    @commands.command()
    async def slot_above(self, ctx):
        await ctx.bot.body(ctx)

    @commands.command()
    @commands.cooldown(1, 60, BucketType.user)
    async def user_below(self, ctx):
        await ctx.bot.body(ctx)

    @commands.cooldown(1, 60, BucketType.user)
    @commands.command()
    async def user_above(self, ctx):
        await ctx.bot.body(ctx)

    @commands.command()
    @commands.cooldown(1, 60)
    async def global_below(self, ctx):
        await ctx.bot.body(ctx)

    @commands.cooldown(1, 60)
    @commands.command()
    async def global_above(self, ctx):
        await ctx.bot.body(ctx)


@pytest.mark.parametrize('name', [command.name for command in Limited.__cog_commands__])
@pytest.mark.asyncio
async def test_cog_instances_have_their_own_limits(name):
    for _ in range(2):
        bot = await FakeBot.create()
        await bot.add_cog(Limited())
        for _ in range(2):
            await invoke(bot, 'text', name, 1)
        assert bot.order == [1]


def test_copies_have_their_own_limits():
    first, second = Limited(), Limited()
    first.slot_below.update(help='new')
    first.global_below.update(help='new')
    for name in ('slot_below', 'slot_above', 'global_below', 'global_above'):
        original = getattr(first, name)
        copies = [getattr(Limited, name), original, getattr(second, name), original.copy(), original.copy(), original.copy().copy()]
        assert len({id(copy._buckets) for copy in copies}) == len(copies)
        assert len({id(copy._buckets._cooldown) for copy in copies if copy._buckets.valid}) in (0, len(copies))
        assert len({id(copy._max_concurrency) for copy in copies if copy._max_concurrency}) in (0, len(copies))


def test_limiter_subclasses_do_not_share_state_with_their_copies():
    class Limiter(commands.MaxConcurrency):
        def __init__(self, number, *, per, wait):
            super().__init__(number, per=per, wait=wait)
            self.uses = {}

    class Mapping(commands.CooldownMapping):
        def __init__(self, original, type):
            super().__init__(original, type)
            self.uses = {}

    class Dynamic(commands.DynamicCooldownMapping):
        def __init__(self, factory, type):
            super().__init__(factory, type)
            self.uses = {}

    def factory(ctx):
        return None

    limiter = Limiter(2, per=BucketType.user, wait=True)

    class Cog(commands.Cog):
        @commands.command(max_concurrency=limiter, cooldown=Mapping(commands.Cooldown(1, 60), BucketType.user))
        async def fixed(self, ctx):
            ...

        @commands.command(cooldown=Dynamic(factory, BucketType.user))
        async def dynamic(self, ctx):
            ...

    first, second = Cog(), Cog()
    for a, b, cls in (
        (first.fixed._max_concurrency, second.fixed._max_concurrency, Limiter),
        (first.fixed._buckets, second.fixed._buckets, Mapping),
        (first.dynamic._buckets, second.dynamic._buckets, Dynamic),
    ):
        assert type(a) is type(b) is cls
        assert a.uses is not b.uses
    assert (first.fixed._max_concurrency.number, first.fixed._max_concurrency.wait) == (2, True)
    assert first.dynamic._buckets._factory is factory


def test_limiter_subclasses_with_another_constructor_can_be_copied():
    class Limiter(commands.MaxConcurrency):
        def __init__(self, label):
            super().__init__(1, per=BucketType.default, wait=False)
            self.label = label

    class Mapping(commands.CooldownMapping):
        def __init__(self, label):
            super().__init__(commands.Cooldown(1, 60), BucketType.user)
            self.label = label

    for original in (Limiter('x'), Mapping('x')):
        copy = original.copy()
        assert type(copy) is type(original)
        assert copy.label == 'x'
    limiter, mapping = Limiter('x'), Mapping('x')
    assert limiter.copy()._mapping is not limiter._mapping
    assert mapping.copy()._cache is not mapping._cache
    assert mapping.copy()._cooldown is not mapping._cooldown


@pytest.mark.asyncio
async def test_commands_can_share_a_cooldown_on_purpose():
    cooldown = commands.CooldownMapping.from_cooldown(1, 60, BucketType.user)
    attributes = {'cooldown': commands.CooldownMapping.from_cooldown(1, 60, BucketType.user)}

    class Arguments(commands.Cog):
        @commands.command(cooldown=cooldown)
        async def first(self, ctx):
            await ctx.bot.body(ctx)

        @commands.command(cooldown=cooldown)
        async def second(self, ctx):
            await ctx.bot.body(ctx)

    class Attributes(commands.Cog, command_attrs=attributes):
        @commands.command()
        async def first(self, ctx):
            await ctx.bot.body(ctx)

        @commands.command()
        async def second(self, ctx):
            await ctx.bot.body(ctx)

        @commands.command(cooldown=None)
        async def free(self, ctx):
            ctx.bot.order.append('free')

    for cog in (Arguments, Attributes, Arguments, Attributes):
        bot = await FakeBot.create()
        await bot.add_cog(cog())
        for name in ('first', 'second'):
            await invoke(bot, 'text', name, 1)
        assert bot.order == [1]
        if cog is Attributes:
            for _ in range(2):
                await invoke(bot, 'text', 'free', 1)
            assert bot.order == [1, 'free', 'free']


# app_commands.checks.cooldown


limited = app_commands.checks.cooldown(1, 60)


async def use(interaction):
    interaction.client.order.append(interaction.command.qualified_name)


class Nested(app_commands.Group, name='nested', description='...'):
    @app_commands.command(description='...')
    @limited
    async def child(self, interaction):
        await use(interaction)


class AppLimited(commands.Cog):
    __hash__ = None  # type: ignore
    group = app_commands.Group(name='group', description='...')
    nested = Nested()

    def __init__(self):
        self.made = app_commands.Command(name='made', description='...', callback=self.for_command)
        self.menu = app_commands.ContextMenu(name='menu', callback=self.for_menu)

    @app_commands.command(description='...')
    @limited
    async def plain(self, interaction):
        await use(interaction)

    @group.command(description='...')
    @limited
    async def child(self, interaction):
        await use(interaction)

    @commands.hybrid_command(description='...')
    @limited
    async def hybrid(self, ctx):
        await use(ctx.interaction)

    @commands.hybrid_group(fallback='main', description='...')
    @limited
    async def bridge(self, ctx):
        await use(ctx.interaction)

    @bridge.command(description='...')
    @limited
    async def part(self, ctx):
        await use(ctx.interaction)

    @limited
    async def for_command(self, interaction):
        await use(interaction)

    @limited
    async def for_menu(self, interaction, user: discord.User):
        await use(interaction)


class AppLimitedGroup(commands.GroupCog, group_name='grouped', group_description='...'):
    @app_commands.command(description='...')
    @limited
    async def one(self, interaction):
        await use(interaction)

    @app_commands.command(description='...')
    @limited
    async def two(self, interaction):
        await use(interaction)


@pytest.mark.asyncio
async def test_app_command_cooldown_is_shared_within_a_cog_instance():
    names = ['plain', 'group child', 'nested child', 'hybrid', 'bridge main', 'bridge part', 'made', 'menu']
    for cog in (AppLimited(), AppLimited(), AppLimitedGroup(), AppLimitedGroup()):
        bot = await FakeBot.create()
        await bot.add_cog(cog)
        mine = ['grouped one', 'grouped two']
        if isinstance(cog, AppLimited):
            bot.tree.add_command(cog.made)
            bot.tree.add_command(cog.menu)
            mine = names
        # Each user begins with another command and then tries all of them
        for user, name in enumerate(mine):
            for other in mine[user:] + mine[:user]:
                await invoke(bot, 'slash', other, user + 1, target=1 if other == 'menu' else None)
        assert bot.order == mine


@pytest.mark.asyncio
async def test_app_command_cooldown_is_shared_outside_of_cogs():
    bot = await FakeBot.create()
    check = app_commands.checks.cooldown(1, 60)
    for name in ('first', 'second'):

        @bot.tree.command(name=name, description='...')
        @check
        async def work(interaction):
            await use(interaction)

    for name in ('first', 'second'):
        await invoke(bot, 'slash', name, 1)
    assert bot.order == ['first']


@pytest.mark.asyncio
async def test_app_command_cooldown_does_not_keep_removed_cogs():
    class Cog(commands.Cog):
        @app_commands.command(description='...')
        @app_commands.checks.cooldown(1, 60)
        async def work(self, interaction):
            await use(interaction)

    bot = await FakeBot.create()
    await bot.add_cog(Cog())
    cog = weakref.ref(bot.get_cog('Cog'))
    await invoke(bot, 'slash', 'work', 1)
    assert bot.order == ['work']
    await bot.remove_cog('Cog')
    await settle()
    gc.collect()
    assert cog() is None


# Cooldowns in time


def add_limited(bot, kind, check=None):
    """A command with one use per 60 seconds, and when its accepted uses were sent."""
    accepted = []
    if kind == 'text':

        @bot.command()
        @commands.cooldown(1, 60, BucketType.user)
        async def work(ctx):
            accepted.append(seconds(ctx.message))

        if check:
            work.add_check(lambda ctx: check(ctx.message))
    else:

        @bot.tree.command(description='...')
        @app_commands.checks.cooldown(1, 60)
        @app_commands.check(check or (lambda interaction: True))
        async def work(interaction):
            accepted.append(seconds(interaction))

    return accepted


@text_and_slash
@pytest.mark.asyncio
async def test_one_use_is_accepted_when_the_cooldown_ends(kind):
    bot = await FakeBot.create()
    accepted = add_limited(bot, kind)
    for at in (0, 59, 60, 60, 60, 61, 119, 120):
        await invoke(bot, kind, 'work', 1, at=NOW + at)
    assert accepted == [0, 60, 120]


@text_and_slash
@pytest.mark.asyncio
async def test_late_old_message_does_not_end_the_cooldown(kind):
    bot = await FakeBot.create()
    slow = asyncio.Event()

    async def check(source):
        if seconds(source) == 0:
            await slow.wait()
        return True

    accepted = add_limited(bot, kind, check)
    await invoke(bot, kind, 'work', 1, at=NOW)
    await invoke(bot, kind, 'work', 1, at=NOW + 50)
    slow.set()
    await settle()
    await invoke(bot, kind, 'work', 1, at=NOW + 61)
    assert accepted == [50]


@pytest.mark.parametrize('query', ['is_on_cooldown', 'get_cooldown_retry_after', 'reset_cooldown'])
@pytest.mark.asyncio
async def test_asking_for_the_cooldown_does_not_depend_on_the_local_clock(query):
    bot = await FakeBot.create()
    accepted = add_limited(bot, 'text')
    answers = []

    @bot.command()
    async def ask(ctx):
        with patch('discord.ext.commands.cooldowns.time.time', return_value=ctx.message.created_at.timestamp() + 2):
            answers.append(getattr(bot.get_command('work'), query)(ctx))

    await invoke(bot, 'text', 'work', 1, at=NOW)
    # Resetting the cooldown of user 2 does not reset the one of user 1
    await invoke(bot, 'text', 'ask', 2 if query == 'reset_cooldown' else 1, at=NOW + 59)
    await invoke(bot, 'text', 'work', 1, at=NOW + 59)
    assert accepted == [0]
    assert answers == [{'is_on_cooldown': True, 'get_cooldown_retry_after': 1.0, 'reset_cooldown': None}[query]]


@pytest.mark.asyncio
async def test_message_that_waited_is_measured_by_the_time_it_was_sent():
    bot = await FakeBot.create()

    @bot.command()
    @commands.cooldown(1, 60)
    @commands.max_concurrency(1, wait=True)
    async def work(ctx):
        await bot.body(ctx)

    await invoke(bot, 'text', 'work', 1, at=NOW)
    await invoke(bot, 'text', 'work', 2, at=NOW + 1)
    await end(bot, 1)
    assert bot.error_types == [commands.CommandOnCooldown]


@pytest.mark.asyncio
async def test_simultaneous_uses_share_a_dynamic_cooldown():
    bot = await FakeBot.create()
    ready = asyncio.Event()
    errors = []

    @bot.tree.error
    async def on_error(interaction, error):
        errors.append(type(error))

    async def factory(interaction):
        await ready.wait()
        return app_commands.Cooldown(1, 60)

    @bot.tree.command(description='...')
    @app_commands.checks.dynamic_cooldown(factory)
    async def work(interaction):
        await use(interaction)

    for _ in range(5):
        await invoke(bot, 'slash', 'work', 1)
    ready.set()
    await settle()
    assert bot.order == ['work']
    assert errors == [app_commands.CommandOnCooldown] * 4


@pytest.mark.parametrize('slow', ['key', 'factory'])
@pytest.mark.asyncio
async def test_dynamic_cooldown_that_expired_while_waiting_is_not_used(slow):
    """The use of second 0 gets a cooldown of 1 second, and later ones get 60 seconds."""
    bot = await FakeBot.create()
    first, second = asyncio.Event(), asyncio.Event()
    accepted = []

    async def key(interaction):
        if slow == 'key' and seconds(interaction) == 10:
            await second.wait()
        return 1

    async def factory(interaction):
        if seconds(interaction) == 0:
            await first.wait()
            return app_commands.Cooldown(1, 1)
        if slow == 'factory' and seconds(interaction) == 10:
            await second.wait()
        return app_commands.Cooldown(1, 60)

    @bot.tree.command(description='...')
    @app_commands.checks.dynamic_cooldown(factory, key=key)
    async def work(interaction):
        accepted.append(seconds(interaction))

    for at in (0, 10):
        await invoke(bot, 'slash', 'work', 1, at=NOW + at)
    for event in (first, second):
        event.set()
        await settle()
    await invoke(bot, 'slash', 'work', 1, at=NOW + 12)
    assert accepted == [0, 10]


@pytest.mark.asyncio
async def test_dynamic_cooldown_of_none_accepts_although_another_use_has_one():
    bot = await FakeBot.create()
    accepted = []

    async def factory(interaction):
        await asyncio.sleep(0)
        return app_commands.Cooldown(1, 60) if seconds(interaction) == 0 else None

    @bot.tree.command(description='...')
    @app_commands.checks.dynamic_cooldown(factory)
    async def work(interaction):
        accepted.append(seconds(interaction))

    bot.slash('work', 1, at=NOW)
    bot.slash('work', 1, at=NOW + 1)
    await settle()
    assert accepted == [0, 1]
