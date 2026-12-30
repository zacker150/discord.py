"""max_concurrency and cooldowns, of ext.commands and of app_commands."""

from __future__ import annotations

import asyncio

import discord
from discord.ext import commands
from discord.ext.commands.core import hooked_wrapped_callback
import pytest
import pytest_asyncio

from fake_discord import CATEGORY_B, CHANNEL, HIGH_ROLE, LOW_ROLE, THREAD, FakeBot, message_data, settle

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
