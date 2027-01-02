"""max_concurrency and cooldowns, of ext.commands and of app_commands."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import gc
import sys
import weakref
from typing import List
from types import SimpleNamespace

import discord
from discord import app_commands
from discord.ext import commands
from discord.ext.commands.core import hooked_wrapped_callback
import pytest
import pytest_asyncio

from fakes.clock import settle, wall
from limits_application import BOT, CATEGORY_A, CATEGORY_B, GUILD, HIGH_ROLE, LOW_ROLE, Application, World, sent

BucketType = commands.BucketType


def slots(command):
    """The keys that a limiter keeps a semaphore for. Empty if nobody uses the command."""
    return command._max_concurrency._mapping


class FakeBot(commands.Bot):
    """A bot that is logged in to tests/fakes in memory. An invocation is named after the user who made it."""

    # Of the current test, see the fixture below
    world: World
    bots: List[FakeBot]
    logins: contextlib.AsyncExitStack

    def __init__(self):
        super().__init__(**BOT)
        self.app: Application
        self.errors = []  # (user, error)
        self.running = set()  # users whose command is inside of body()
        self.most = 0  # the most that ever ran at once
        self.order = []  # users in the order their commands started
        self.tasks = {}  # user -> task of the latest command, see remember_tasks
        self._gates = {}
        self._finishing = False  # see finish_all

    @classmethod
    async def create(cls, roles=None):
        """Log a bot in until the test ends. `roles` maps some users to their roles."""
        bot = cls()
        bot.app = Application(bot, 900 + len(cls.bots), cls.world, roles=roles)
        await cls.logins.enter_async_context(bot.app.connected(memory=True))
        cls.bots.append(bot)
        return bot

    async def on_command_error(self, ctx, error):
        self.errors.append((ctx.author.id, error))

    @property
    def error_types(self):
        return [type(error) for _, error in self.errors]

    async def body(self, ctx):
        """A command that runs until finish() is called."""
        user = ctx.author.id
        self.running.add(user)
        self.order.append(user)
        self.most = max(self.most, len(self.running))
        try:
            if not self._finishing:
                await self._gates.setdefault(user, asyncio.Event()).wait()
        finally:
            self.running.discard(user)
            self._gates.pop(user, None)

    def finish(self, user):
        self._gates[user].set()

    def finish_all(self):
        """End the commands that are inside of body(), and let those that get there later end at once."""
        self._finishing = True
        for gate in self._gates.values():
            gate.set()

    def remember_tasks(self, command):
        def check(ctx):
            self.tasks[ctx.author.id] = asyncio.current_task()
            return True

        command.add_check(check)

    # Changes in Discord. They return when the bot has noticed

    async def change_roles(self, user, roles):
        self.app.change_roles(user, roles)
        await self.wait_for('member_update')

    async def move_channel(self, category):
        self.app.move_channel(0, category)
        await self.wait_for('guild_channel_update')

    async def delete_channel(self):
        self.app.delete_channel(0)
        await self.wait_for('guild_channel_delete')


async def invoke(bot, kind, name, user, **kwargs):
    if kind == 'slash' and name.split()[0] not in bot.app.registered():
        bot.app.register()
    bot.app.invoke('slash' if kind == 'slash' else 'text', name, user, **kwargs)
    await settle()


async def end(bot, user):
    bot.finish(user)
    await settle()


async def make_context(bot, name, user):
    """A context for code that calls prepare itself."""
    data = bot.app.message_data('!' + name, user)
    channel = bot.get_channel(int(data['channel_id']))
    return await bot.get_context(discord.Message(state=bot._connection, channel=channel, data=data))


@pytest_asyncio.fixture(autouse=True)
async def finish_commands(monkeypatch):
    """End the commands that a test left running or waiting, also if it failed. Then no slot may be taken."""
    bots = []
    world = World()
    others = asyncio.all_tasks()
    async with contextlib.AsyncExitStack() as logins:
        logins.enter_context(wall(world.local))
        for name, value in dict(world=world, bots=bots, logins=logins).items():
            monkeypatch.setattr(FakeBot, name, value, raising=False)
        yield
        for bot in bots:
            bot.finish_all()
        await settle()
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


class WrittenOut(commands.HybridCommand):
    """Overrides prepare without super().prepare, in the way the library itself used to do it."""

    with_message = False

    async def prepare(self, ctx):
        ctx.command = self
        if not await self.can_run(ctx):
            raise commands.CheckFailure
        limited = ctx.message if self.with_message else ctx
        await self._max_concurrency.acquire(limited)
        try:
            await self._parse_arguments(ctx)
            await self.call_before_hooks(ctx)
        except:
            await self._max_concurrency.release(limited)
            raise


class WrittenOutWithMessage(WrittenOut):
    with_message = True


class WrittenOutGroup(commands.Group):
    with_message = False
    prepare = WrittenOut.prepare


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

    @bot.event
    async def on_message(message):
        if message.author.id > 3:
            # A command ends, and this message is handled in the same iteration of the event loop
            bot.finish(message.author.id - 3)
            await asyncio.sleep(0)
        await bot.process_commands(message)

    for user in (1, 2, 3):
        await invoke(bot, 'text', 'work', user)
    for user in range(4, 20):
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


@pytest.mark.parametrize('cls', [commands.Command, OldInvoke, WrittenOut, WrittenOutWithMessage])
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
    await bot.change_roles(1, [LOW_ROLE, HIGH_ROLE])
    await end(bot, 1)
    if not wait:
        await invoke(bot, 'text', 'work', 2)
    # The slot of 3, who has the new role of 1, is still taken
    await invoke(bot, 'text', 'work', 4)
    assert bot.running == {2, 3}


@pytest.mark.asyncio
async def test_command_may_invoke_itself_after_its_channel_moved():
    bot = await FakeBot.create()
    taken = []

    @bot.command()
    @commands.max_concurrency(1, BucketType.category)
    async def work(ctx):
        taken.append(list(slots(work)))
        if len(taken) == 1:
            await bot.move_channel(CATEGORY_B)
            await work.invoke(ctx)
            taken.append(list(slots(work)))

    await invoke(bot, 'text', 'work', 1)
    outer, both, after = taken
    assert len(both) == 2
    # The inner invocation gave back its own slot, not the older one
    assert after == outer
    assert slots(work) == {}


@pytest.mark.asyncio
async def test_copy_of_a_context_remembers_its_own_slots():
    bot = await FakeBot.create()
    tasks = []
    taken = []
    finish = asyncio.Event()

    @bot.command()
    @commands.max_concurrency(1, BucketType.category)
    async def work(ctx):
        taken.append(set(slots(work)))
        if len(taken) == 1:
            await bot.move_channel(CATEGORY_B)
            tasks.append(asyncio.create_task(work.invoke(copy.copy(ctx))))
            await settle()
        else:
            await finish.wait()

    await invoke(bot, 'text', 'work', 1)
    await settle()
    outer, both = taken
    # Only the invocation with the copy still runs
    assert set(slots(work)) == both - outer
    finish.set()
    await tasks[0]
    assert slots(work) == {}


@pytest.mark.parametrize('first', [0, 1])
@pytest.mark.asyncio
async def test_simultaneous_uses_with_one_context_give_back_their_own_slots(first):
    bot = await FakeBot.create()
    finish = [asyncio.Event(), asyncio.Event()]
    taken = []

    @bot.command()
    @commands.max_concurrency(1, BucketType.category)
    async def work(ctx):
        taken.append(set(slots(work)))
        await finish[len(taken) - 1].wait()

    ctx = await make_context(bot, 'work', 1)
    tasks = []
    for _ in finish:
        tasks.append(asyncio.create_task(work.invoke(ctx)))
        await settle()
        await bot.move_channel(CATEGORY_B)
    keys = [taken[0], taken[1] - taken[0]]
    finish[first].set()
    await tasks[first]
    # The other one still runs
    assert set(slots(work)) == keys[1 - first]
    finish[1 - first].set()
    await tasks[1 - first]
    assert slots(work) == {}


@pytest.mark.parametrize('acquired', ['alone', 'by prepare', 'by prepare and its hook'])
@pytest.mark.parametrize('with_message', [False, True])
@pytest.mark.asyncio
async def test_release_by_hand_begins_with_the_slots_that_were_acquired_by_hand(acquired, with_message):
    bot = await FakeBot.create()
    in_callback = False

    @bot.command()
    @commands.max_concurrency(2, BucketType.category)
    async def work(ctx):
        nonlocal in_callback
        in_callback = True
        limiter = work._max_concurrency
        source = ctx.message if with_message else ctx
        own = set(slots(work))
        await bot.move_channel(CATEGORY_B)
        if acquired == 'alone':
            await limiter.acquire(source)
        else:
            await work.prepare(ctx)
        assert len(slots(work)) == 2
        for _ in range(2 if acquired == 'by prepare and its hook' else 1):
            await limiter.release(source)
        assert set(slots(work)) == own
        await limiter.release(source)
        assert slots(work) == {}

    @work.before_invoke
    async def before(ctx):
        if in_callback and acquired == 'by prepare and its hook':
            await work._max_concurrency.acquire(ctx)

    await invoke(bot, 'text', 'work', 1)
    assert in_callback
    assert bot.errors == []


@pytest.mark.parametrize('other', ['ended', 'running', 'running and prepared'])
@pytest.mark.asyncio
async def test_release_by_hand_leaves_the_slots_of_other_invocations_with_the_message(other):
    bot = await FakeBot.create()
    tasks = []
    finish = asyncio.Event()

    @bot.command()
    @commands.max_concurrency(2, BucketType.category)
    async def work(ctx):
        if tasks:
            if other == 'running and prepared':
                await work.prepare(ctx)
            await finish.wait()
            return
        own = set(slots(work))
        await bot.move_channel(CATEGORY_B)
        tasks.append(asyncio.create_task(work.invoke(ctx)))
        if other == 'ended':
            finish.set()
        await settle()
        assert len(slots(work)) == 2
        await work._max_concurrency.release(ctx)
        assert len(slots(work)) == 1
        assert not own & set(slots(work))

    @work.after_invoke
    async def after(ctx):
        if other == 'ended' and asyncio.current_task() in tasks:
            await work._max_concurrency.acquire(ctx)

    ctx = await make_context(bot, 'work', 1)
    await work.invoke(ctx)
    # The end of the command that released by hand has not given back the other slot
    assert len(slots(work)) == 1
    finish.set()
    await tasks[0]
    if other != 'running':
        await work._max_concurrency.release(ctx)
    assert slots(work) == {}


@pytest.mark.asyncio
async def test_slots_that_are_acquired_by_hand_are_released_by_hand():
    bot = await FakeBot.create()
    taken = []

    @bot.command()
    @commands.max_concurrency(2, BucketType.category)
    async def work(ctx):
        limiter = work._max_concurrency
        for key in (CATEGORY_B, CATEGORY_A):
            await bot.move_channel(key)
            await limiter.acquire(ctx)
        # The latest one, so the older one is left with its key
        await limiter.release(ctx)
        taken.append({key: semaphore.value for key, semaphore in slots(work).items()})

    ctx = await make_context(bot, 'work', 1)
    await work.invoke(ctx)
    assert taken == [{CATEGORY_A: 1, CATEGORY_B: 1}]
    # The end of the command gave back its own slot, and not the later one
    assert set(slots(work)) == {CATEGORY_B}
    await work._max_concurrency.release(ctx)
    assert slots(work) == {}


@pytest.mark.parametrize('place', ['callback', 'outside'])
@pytest.mark.asyncio
async def test_slot_that_a_check_acquired_is_not_the_one_of_the_command(place):
    bot = await FakeBot.create()

    @bot.command()
    @commands.max_concurrency(1, BucketType.category)
    async def work(ctx):
        if place == 'callback':
            await work._max_concurrency.release(ctx)
        await bot.body(ctx)

    @work.add_check
    async def check(ctx):
        await work._max_concurrency.acquire(ctx)
        await bot.move_channel(CATEGORY_B)
        return True

    ctx = await make_context(bot, 'work', 1)
    task = asyncio.create_task(work.invoke(ctx))
    await settle()
    if place == 'outside':
        await work._max_concurrency.release(ctx)
    # This released the one of the check, although the one of the command is later
    assert set(slots(work)) == {CATEGORY_B}
    await end(bot, 1)
    await task
    assert slots(work) == {}


@pytest.mark.asyncio
async def test_equal_messages_have_their_own_slots():
    bot = await FakeBot.create()
    limiter = commands.MaxConcurrency(1, per=BucketType.category, wait=False)
    data = bot.app.message_data('!work', 1)

    def message():
        return discord.Message(state=bot._connection, channel=bot.get_channel(int(data['channel_id'])), data=data)

    first, second = message(), message()
    assert first == second
    await limiter.acquire(first)
    await limiter.release(first)
    await limiter.acquire(second)
    del first
    gc.collect()
    await bot.move_channel(CATEGORY_B)
    await limiter.release(second)
    assert limiter._mapping == {}


@pytest.mark.asyncio
async def test_equal_messages_with_other_keys_release_their_own_slots():
    bot = await FakeBot.create()
    limiter = commands.MaxConcurrency(1, per=BucketType.category, wait=False)
    data = bot.app.message_data('!work', 1)

    def message():
        # The category does not change later
        channel = copy.copy(bot.get_channel(int(data['channel_id'])))
        return discord.Message(state=bot._connection, channel=channel, data=data)

    first = message()
    await limiter.acquire(first)
    await bot.move_channel(CATEGORY_B)
    second = message()
    assert first == second
    await limiter.acquire(second)
    await limiter.release(first)
    assert set(limiter._mapping) == {CATEGORY_B}
    await bot.move_channel(CATEGORY_A)
    # That one has no slot
    await limiter.release(message())
    assert set(limiter._mapping) == {CATEGORY_B}
    await limiter.release(second)
    assert limiter._mapping == {}


@pytest.mark.asyncio
async def test_release_outside_of_commands_leaves_the_slots_of_running_ones():
    bot = await FakeBot.create()
    finish = asyncio.Event()

    @bot.command()
    @commands.max_concurrency(1, BucketType.category)
    async def work(ctx):
        await finish.wait()

    @work.after_invoke
    async def after(ctx):
        if len(slots(work)) == 0:
            await work._max_concurrency.acquire(ctx)

    ctx = await make_context(bot, 'work', 1)
    finish.set()
    await work.invoke(ctx)
    ended = set(slots(work))
    finish.clear()
    await bot.move_channel(CATEGORY_B)
    task = asyncio.create_task(work.invoke(ctx))
    await settle()
    assert len(slots(work)) == 2
    await work._max_concurrency.release(ctx)
    assert len(slots(work)) == 1
    assert not ended & set(slots(work))
    # Its after hook finds the slot of nobody, so it takes one again
    finish.set()
    await task
    await work._max_concurrency.release(ctx)
    assert slots(work) == {}


@pytest.mark.asyncio
async def test_commands_with_one_context_give_back_their_own_slots():
    bot = await FakeBot.create()
    tasks = []
    finish = asyncio.Event()

    @bot.command()
    @commands.max_concurrency(1, BucketType.user)
    async def background(ctx):
        await finish.wait()

    @bot.command()
    @commands.max_concurrency(1, BucketType.guild)
    async def work(ctx):
        tasks.append(asyncio.create_task(background.invoke(ctx)))
        await settle()

    await invoke(bot, 'text', 'work', 1)
    await settle()
    assert slots(work) == {}
    assert slots(background) != {}
    finish.set()
    await tasks[0]
    assert slots(background) == {}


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
        await bot.move_channel(CATEGORY_B)
    else:
        # A thread has no category without its parent
        await invoke(bot, 'text', 'work', 1, thread=True)
        await bot.delete_channel()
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
    async def inner(ctx): ...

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


@pytest.mark.parametrize('with_message', [False, True])
@pytest.mark.parametrize('place', ['prepare', 'error handler', 'callback', 'after hook'])
@text_and_slash
@pytest.mark.asyncio
async def test_slot_may_be_released_by_hand(kind, place, with_message):
    async def release(ctx, here):
        if ctx.author.id == 2 and place == here:
            await command._max_concurrency.release(ctx.message if with_message else ctx)

    class Careful(commands.HybridCommand):
        async def prepare(self, ctx):
            await super().prepare(ctx)
            if ctx.author.id == 2 and place in ('prepare', 'error handler'):
                await release(ctx, 'prepare')
                raise commands.CommandError

    bot = await FakeBot.create()

    @commands.max_concurrency(2)
    async def work(ctx):
        await release(ctx, 'callback')
        if ctx.author.id != 2:
            await bot.body(ctx)

    command = Careful(work, name='work')
    bot.add_command(command)

    @command.error
    async def on_error(ctx, error):
        await release(ctx, 'error handler')

    @command.after_invoke
    async def after(ctx):
        await release(ctx, 'after hook')

    # 1 runs all the time, so it would be noticed if a slot were given back twice
    for user in (1, 2, 3, 4):
        await invoke(bot, kind, 'work', user)
    assert bot.running == {1, 3}
    for user in (1, 3):
        await end(bot, user)
    assert slots(command) == {}


class Logged(commands.MaxConcurrency):
    async def acquire(self, message):
        await super().acquire(message)


@pytest.mark.parametrize('limiter', [commands.MaxConcurrency, Logged])
@pytest.mark.parametrize(
    ('place', 'reason'),
    [
        ('prepare', 'refused'),
        ('prepare', 'failed check'),
        ('prepare', 'cancelled'),
        ('prepare', 'update'),
        ('error handler', 'refused'),
        ('error handler', 'failed check'),
        ('error handler', 'failed global check'),
        ('error handler', 'update'),
    ],
)
@text_and_slash
@pytest.mark.asyncio
async def test_release_by_hand_without_a_slot_frees_none(kind, place, reason, limiter):
    def limit():
        return limiter(1, per=BucketType.default, wait=reason == 'cancelled')

    async def release(ctx):
        if reason == 'update':
            # 3 takes the slot of the new limiter
            command.update(max_concurrency=limit())
            await invoke(bot, kind, 'work', 3)
        await command._max_concurrency.release(ctx)

    class Careful(commands.HybridCommand):
        async def prepare(self, ctx):
            try:
                await super().prepare(ctx)
            except BaseException:
                if ctx.author.id == 2 and place == 'prepare':
                    await release(ctx)
                raise

    bot = await FakeBot.create()

    async def work(ctx):
        await bot.body(ctx)

    command = Careful(work, name='work', max_concurrency=limit())
    bot.add_command(command)
    bot.remember_tasks(command)
    command.add_check(lambda ctx: reason != 'failed check' or ctx.author.id != 2)
    bot.check_once(lambda ctx: reason != 'failed global check' or ctx.author.id != 2)

    @command.error
    async def on_error(ctx, error):
        if ctx.author.id == 2 and place == 'error handler':
            await release(ctx)

    await invoke(bot, kind, 'work', 1)
    await invoke(bot, kind, 'work', 2)
    if reason == 'cancelled':
        bot.tasks[2].cancel()
        await settle()
    await invoke(bot, kind, 'work', 4)
    assert bot.running == ({1, 3} if reason == 'update' else {1})


@pytest.mark.parametrize('place', ['hook', 'callback'])
@text_and_slash
@pytest.mark.asyncio
async def test_slot_is_given_back_after_the_message_of_the_context_was_replaced(kind, place):
    bot = await FakeBot.create()
    limiter = commands.MaxConcurrency(1, per=BucketType.user, wait=False)
    other = await make_context(bot, 'other', 2)

    @bot.hybrid_command(max_concurrency=limiter)
    async def work(ctx):
        ctx.message = other.message

    @work.before_invoke
    async def hook(ctx):
        if place == 'hook':
            ctx.message = other.message
            raise commands.CommandError

    await limiter.acquire(other)
    await invoke(bot, kind, 'work', 1)
    # That one was not taken for the command
    assert set(slots(work)) == {2}
    await limiter.release(other)


@pytest.mark.parametrize('replaced', [None, 'before prepare', 'in the callback'])
@pytest.mark.parametrize('second', [False, True])
@text_and_slash
@pytest.mark.asyncio
async def test_limiter_subclass_releases_with_the_message_that_it_acquired_with(kind, second, replaced):
    bot = await FakeBot.create()
    everybody = commands.MaxConcurrency(1, per=BucketType.default, wait=False)

    class Limiter(commands.MaxConcurrency):
        copies = {}

        async def acquire(self, message):
            message = getattr(message, 'message', message)
            if second:
                await super().acquire(message)
                await everybody.acquire(message)
            else:
                self.copies[id(message)] = copy.copy(message)
                await super().acquire(self.copies[id(message)])

        async def release(self, message):
            message = getattr(message, 'message', message)
            if second:
                await everybody.release(message)
                await super().release(message)
            else:
                await super().release(self.copies.pop(id(message)))

    other = await make_context(bot, 'other', 2)

    class Replaces(commands.HybridCommand):
        async def prepare(self, ctx):
            if replaced == 'before prepare':
                ctx.message = other.message
            await super().prepare(ctx)

    async def callback(ctx):
        if replaced == 'in the callback':
            ctx.message = other.message

    work = Replaces(callback, name='work', max_concurrency=Limiter(1, per=BucketType.user, wait=False))
    bot.add_command(work)

    for _ in range(2):
        await invoke(bot, kind, 'work', 1)
        assert slots(work) == everybody._mapping == {}
    assert bot.errors == []


@pytest.mark.asyncio
async def test_release_by_hand_finds_the_slot_after_the_message_was_fetched_again():
    bot = await FakeBot.create()

    @bot.command()
    @commands.max_concurrency(1, BucketType.guild)
    async def work(ctx):
        ctx.message = copy.copy(ctx.message)
        await work._max_concurrency.release(ctx)
        assert slots(work) == {}
        await bot.body(ctx)

    for user in (1, 2):
        await invoke(bot, 'text', 'work', user)
    assert bot.running == {1, 2}


@pytest.mark.parametrize('place', ['prepare', 'task'])
@pytest.mark.asyncio
async def test_context_finds_the_slot_that_a_subclass_took_for_something_else(place):
    bot = await FakeBot.create()
    tasks = []

    class Limiter(commands.MaxConcurrency):
        async def acquire(self, message):
            await super().acquire(SimpleNamespace(author=message.author))

        async def release(self, message):
            if place == 'task':
                tasks.append(asyncio.create_task(super().release(message)))
            else:
                await super().release(message)

    @bot.command(max_concurrency=Limiter(1, per=BucketType.user, wait=False))
    async def work(ctx, number: int): ...

    if place == 'prepare':
        context = await make_context(bot, 'work 1', 1)
        await work.prepare(context)
        assert set(slots(work)) == {1}
        await work._max_concurrency.release(context)
    else:
        # The conversion fails
        await invoke(bot, 'text', 'work x', 1)
        (task,) = tasks
        await task
    assert slots(work) == {}


@pytest.mark.asyncio
async def test_release_by_hand_without_a_slot_does_nothing_if_the_channel_is_gone():
    bot = await FakeBot.create()
    released = []

    @bot.command()
    @commands.max_concurrency(1, BucketType.category)
    async def work(ctx): ...

    @work.add_check
    def never(ctx):
        return False

    @work.error
    async def on_error(ctx, error):
        # A thread has no category without its parent
        await bot.delete_channel()
        await work._max_concurrency.release(ctx)
        released.append(ctx)
        # That could be meant for a slot that somebody has acquired by hand
        with pytest.raises(discord.ClientException):
            await work._max_concurrency.release(ctx.message)
        released.append(ctx.message)

    await invoke(bot, 'text', 'work', 1, thread=True)
    assert len(released) == 2


@pytest.mark.parametrize('limited', [False, True])
@text_and_slash
@pytest.mark.asyncio
async def test_release_by_hand_after_an_update_leaves_the_new_limiter_alone(kind, limited):
    bot = await FakeBot.create()
    contexts = {}

    def limit():
        return commands.MaxConcurrency(1, per=BucketType.default, wait=False)

    @bot.hybrid_command(max_concurrency=limit() if limited else None)
    async def work(ctx):
        contexts[ctx.author.id] = ctx
        await bot.body(ctx)
        # The new one, although this slot is of the old one
        await work._max_concurrency.release(ctx)

    old = work._max_concurrency
    await invoke(bot, kind, 'work', 1)
    work.update(max_concurrency=limit())
    await invoke(bot, kind, 'work', 2)
    assert bot.running == {1, 2}
    # From outside, and at the end of the callback
    await work._max_concurrency.release(contexts[1])
    await invoke(bot, kind, 'work', 3)
    await end(bot, 1)
    await invoke(bot, kind, 'work', 4)
    assert bot.running == {2}
    assert old is None or old._mapping == {}


@text_and_slash
@pytest.mark.asyncio
async def test_release_by_hand_before_the_command_is_prepared_leaves_the_slots_of_others(kind):
    class Early(commands.HybridCommand):
        async def prepare(self, ctx):
            raise commands.CommandError

    bot = await FakeBot.create()
    limiter = commands.MaxConcurrency(1, per=BucketType.default, wait=False)

    async def callback(ctx): ...

    command = Early(callback, name='work', max_concurrency=limiter)
    bot.add_command(command)

    @command.error
    async def on_error(ctx, error):
        await limiter.release(ctx)

    # This one was acquired by hand
    context = await make_context(bot, 'work', 1)
    await limiter.acquire(context)
    await invoke(bot, kind, 'work', 2)
    assert bot.error_types == [commands.CommandError]
    assert slots(command) != {}
    await limiter.release(context)


@text_and_slash
@pytest.mark.asyncio
async def test_slot_of_a_running_invocation_is_not_released_by_another_message(kind):
    bot = await FakeBot.create()

    @bot.hybrid_command()
    @commands.max_concurrency(1)
    async def work(ctx):
        await bot.body(ctx)

    @bot.hybrid_command()
    async def stop(ctx):
        for source in (ctx, ctx.message):
            await work._max_concurrency.release(source)

    for name, user in (('work', 1), ('stop', 2), ('work', 3)):
        await invoke(bot, kind, name, user)
    assert bot.running == {1}
    assert bot.error_types == [commands.MaxConcurrencyReached]


@pytest.mark.parametrize('cls', [commands.Command, WrittenOut])
@pytest.mark.asyncio
async def test_refused_inner_invocation_leaves_the_slot_of_the_outer_one(cls):
    bot = await FakeBot.create()
    limiter = commands.MaxConcurrency(1, per=BucketType.default, wait=False)

    @bot.command(max_concurrency=limiter)
    async def inner(ctx): ...

    @inner.error
    async def on_error(ctx, error):
        await limiter.release(ctx)

    @bot.command(cls=cls, max_concurrency=limiter)
    async def work(ctx):
        await bot.body(ctx)

    @work.before_invoke
    async def before(ctx):
        # Another Context of the same message
        other = await bot.get_context(ctx.message)
        other.command = inner
        await bot.invoke(other)

    for user in (1, 2):
        await invoke(bot, 'text', 'work', user)
    assert bot.running == {1}
    assert bot.error_types == [commands.MaxConcurrencyReached] * 2


@text_and_slash
@pytest.mark.asyncio
async def test_refused_invocation_may_acquire_and_release_by_hand(kind):
    bot = await FakeBot.create()
    refused = {}

    @bot.hybrid_command()
    @commands.max_concurrency(1)
    async def work(ctx):
        await bot.body(ctx)

    @work.error
    async def on_error(ctx, error):
        refused[ctx.author.id] = ctx

    for user in (1, 2):
        await invoke(bot, kind, 'work', user)
    await end(bot, 1)
    await work._max_concurrency.acquire(refused[2])
    await invoke(bot, kind, 'work', 3)
    assert set(refused) == {2, 3}
    await work._max_concurrency.release(refused[2])
    await invoke(bot, kind, 'work', 4)
    assert bot.running == {4}


@pytest.mark.asyncio
async def test_command_without_a_limit_may_release_the_slot_of_another_message():
    bot = await FakeBot.create()
    limiter = commands.MaxConcurrency(1, per=BucketType.default, wait=False)

    @bot.command()
    async def lock(ctx):
        await limiter.acquire(ctx)

    @bot.command()
    async def unlock(ctx):
        await limiter.release(ctx)

    for name in ('lock', 'unlock', 'lock'):
        await invoke(bot, 'text', name, 1)
    assert bot.errors == []
    await invoke(bot, 'text', 'unlock', 1)
    assert limiter._mapping == {}


class Counting(commands.MaxConcurrency):
    """Counts by itself."""

    def __init__(self, number, **kwargs):
        super().__init__(number, **kwargs)
        self.semaphore = asyncio.Semaphore(number)

    async def acquire(self, message):
        await self.semaphore.acquire()

    async def release(self, message):
        self.semaphore.release()


@text_and_slash
@pytest.mark.parametrize('limiter', [commands.MaxConcurrency, Counting])
@pytest.mark.asyncio
async def test_task_of_a_prepare_override_that_waits_gives_the_slot_back(kind, limiter):
    tasks = {}

    class Shielded(commands.HybridCommand):
        async def prepare(self, ctx):
            tasks[ctx.author.id] = asyncio.current_task()
            await asyncio.shield(asyncio.ensure_future(super().prepare(ctx)))

    bot = await FakeBot.create()

    async def work(ctx):
        await bot.body(ctx)

    command = Shielded(work, name='work', max_concurrency=limiter(1, per=BucketType.default, wait=True))
    bot.add_command(command)
    for user in (1, 2):
        await invoke(bot, kind, 'work', user)
    # The shielded task goes on waiting, although the command has ended
    tasks[2].cancel()
    await settle()
    await end(bot, 1)
    assert slots(command) == {}
    await invoke(bot, kind, 'work', 3)
    assert bot.running == {3}


class Shielding(commands.MaxConcurrency):
    async def acquire(self, message):
        await asyncio.shield(asyncio.ensure_future(super().acquire(message)))


class ShieldedWrittenOut(WrittenOut):
    async def prepare(self, ctx):
        ctx.command = self
        assert await self.can_run(ctx)
        await asyncio.shield(asyncio.ensure_future(self._max_concurrency.acquire(ctx)))
        await self._parse_arguments(ctx)


@pytest.mark.parametrize(
    ('cls', 'limiter'),
    [
        (commands.HybridCommand, Shielding),
        (WrittenOut, Shielding),
        (ShieldedWrittenOut, commands.MaxConcurrency),
    ],
)
@text_and_slash
@pytest.mark.asyncio
async def test_slot_that_a_protected_acquire_gets_after_the_end_is_given_back(kind, cls, limiter):
    from discord.ext.commands.cooldowns import _invocation

    bot = await FakeBot.create()
    invocations = []

    class Limiter(limiter):
        async def acquire(self, message):
            invocations.append(_invocation.get())
            await super().acquire(message)

    async def work(ctx):
        await bot.body(ctx)

    command = cls(work, name='work', max_concurrency=Limiter(1, per=BucketType.default, wait=True))
    bot.add_command(command)
    bot.remember_tasks(command)
    context = await make_context(bot, 'work', 1)
    await command._max_concurrency.acquire(context)
    await invoke(bot, kind, 'work', 2)
    # The protected task goes on waiting
    bot.tasks[2].cancel()
    await settle()
    await command._max_concurrency.release(context)
    await settle()
    assert slots(command) == {}
    assert invocations[-1].slot is None
    await invoke(bot, kind, 'work', 3)
    assert bot.running == {3}


@pytest.mark.parametrize('place', ['check', 'before acquire', 'after acquire'])
@text_and_slash
@pytest.mark.asyncio
async def test_protected_prepare_takes_no_slot_after_the_end(kind, place):
    from discord.ext.commands.cooldowns import _invocation

    bot = await FakeBot.create()
    slow = asyncio.Event()
    tasks = {}
    invocations = []

    class Shielded(commands.HybridCommand):
        async def prepare(self, ctx):
            tasks[ctx.author.id] = asyncio.current_task()
            invocations.append(_invocation.get())
            await asyncio.shield(asyncio.ensure_future(super().prepare(ctx)))

    class Limiter(commands.MaxConcurrency):
        taken = 0

        async def acquire(self, message):
            if place == 'before acquire':
                await slow.wait()
            await super().acquire(message)
            self.taken += 1
            if place == 'after acquire':
                await slow.wait()

        async def release(self, message):
            await super().release(message)
            self.taken -= 1

    async def work(ctx):
        await bot.body(ctx)

    command = Shielded(work, name='work', max_concurrency=Limiter(1, per=BucketType.default, wait=False))
    bot.add_command(command)

    @command.add_check
    async def check(ctx):
        if place == 'check':
            await slow.wait()
        return True

    await invoke(bot, kind, 'work', 1)
    tasks[1].cancel()
    await settle()
    # The protected task goes on, although the command has ended
    slow.set()
    await settle()
    assert slots(command) == {}
    assert (invocations[0].ctx, invocations[0].message, invocations[0].slot) == (None, None, None)
    # It was released once
    assert command._max_concurrency.taken == 0
    await invoke(bot, kind, 'work', 2)
    assert bot.running == {2}


@pytest.mark.asyncio
async def test_slot_that_a_protected_acquire_gets_after_a_cancelled_prepare_is_given_back():
    bot = await FakeBot.create()

    @bot.command(max_concurrency=Shielding(1, per=BucketType.default, wait=True))
    async def work(ctx): ...

    first, second = await make_context(bot, 'work', 1), await make_context(bot, 'work', 2)
    await work.prepare(first)
    task = asyncio.create_task(work.prepare(second))
    await settle()
    task.cancel()
    await settle()
    await work._max_concurrency.release(first)
    await settle()
    assert slots(work) == {}


@text_and_slash
@pytest.mark.asyncio
async def test_command_that_python_collects_does_not_disturb_the_running_one(kind):
    class Collecting(commands.HybridCommand):
        async def prepare(self, ctx):
            # Python can do that at any time
            gc.collect()
            await super().prepare(ctx)

    bot = await FakeBot.create()

    @bot.hybrid_command()
    @commands.max_concurrency(1)
    async def forgotten(ctx):
        # Nobody refers to the future, so nobody refers to the task that waits for it
        await asyncio.get_running_loop().create_future()

    @commands.max_concurrency(1)
    async def work(ctx):
        await bot.body(ctx)

    command = Collecting(work, name='work')
    bot.add_command(command)
    gc.collect()
    gc.disable()
    try:
        await invoke(bot, kind, 'forgotten', 1)
        assert slots(forgotten) != {}
        for user in (2, 3):
            await invoke(bot, kind, 'work', user)
    finally:
        gc.enable()
    assert slots(forgotten) == {}
    assert bot.running == {2}
    await end(bot, 2)
    assert slots(command) == {}


@text_and_slash
@pytest.mark.asyncio
async def test_command_that_python_collects_during_a_check_raises_nothing(kind, monkeypatch):
    bot = await FakeBot.create()

    @bot.hybrid_command()
    async def forgotten(ctx): ...

    @forgotten.add_check
    async def check(ctx):
        tasks.append(weakref.ref(asyncio.current_task()))
        # Nobody refers to the future, so nobody refers to the task that waits for it
        await asyncio.get_running_loop().create_future()

    errors, tasks = [], []
    # Python must not collect it by itself, before the check below
    gc.collect()
    gc.disable()
    try:
        monkeypatch.setattr(sys, 'unraisablehook', lambda error: errors.append(repr(error.exc_value)))
        await invoke(bot, kind, 'forgotten', 1)
        assert [task() is None for task in tasks] == [False]
        gc.collect()
        assert [task() is None for task in tasks] == [True]
        assert errors == []
    finally:
        gc.enable()


@pytest.mark.parametrize('limited', [False, True])
@text_and_slash
@pytest.mark.asyncio
async def test_task_that_outlives_the_command_does_not_keep_the_context(kind, limited):
    bot = await FakeBot.create()
    contexts, tasks = [], []
    over = asyncio.Event()

    @bot.hybrid_command()
    async def work(ctx):
        contexts.append(weakref.ref(ctx))

    if limited:
        commands.max_concurrency(1)(work)

    @work.before_invoke
    async def before(ctx):
        tasks.append(asyncio.create_task(over.wait()))

    await invoke(bot, kind, 'work', 1)
    gc.collect()
    kept = [ref() for ref in contexts]
    over.set()
    await tasks[0]
    assert kept == [None]


@text_and_slash
@pytest.mark.asyncio
async def test_hook_may_release_and_prepare_for_itself(kind):
    bot = await FakeBot.create()
    contexts = []

    @bot.hybrid_command()
    @commands.max_concurrency(1)
    async def work(ctx):
        await bot.body(ctx)

    @work.before_invoke
    async def before(ctx):
        contexts.append(ctx)
        if len(contexts) == 1:
            await work._max_concurrency.release(ctx)
            await work.prepare(ctx)

    for user in (1, 2):
        await invoke(bot, kind, 'work', user)
    assert bot.running == {1}
    # The end of the command gives back the slot that the hook took instead of the first one
    await end(bot, 1)
    await invoke(bot, kind, 'work', 3)
    await work._max_concurrency.release(contexts[0])
    await invoke(bot, kind, 'work', 4)
    assert bot.running == {3}


@text_and_slash
@pytest.mark.asyncio
async def test_prepare_override_may_release_and_prepare_again(kind):
    class Twice(commands.HybridCommand):
        async def prepare(self, ctx):
            await super().prepare(ctx)
            await self._max_concurrency.release(ctx)
            await super().prepare(ctx)

    bot = await FakeBot.create()

    @commands.max_concurrency(1)
    async def work(ctx):
        await bot.body(ctx)

    command = Twice(work, name='work')
    bot.add_command(command)
    for user in (1, 2):
        await invoke(bot, kind, 'work', user)
    assert bot.running == {1}
    await end(bot, 1)
    assert slots(command) == {}


@text_and_slash
@pytest.mark.asyncio
async def test_prepare_override_that_acquires_itself_may_invoke_a_command_with_the_same_limiter(kind):
    class Early(WrittenOut):
        async def _parse_arguments(self, ctx):
            await helper.invoke(ctx)
            ctx.command = self
            await super()._parse_arguments(ctx)
            if ctx.author.id == 2:
                raise commands.CommandError

    bot = await FakeBot.create()
    limiter = commands.MaxConcurrency(3, per=BucketType.default, wait=False)

    @bot.command(max_concurrency=limiter)
    async def helper(ctx):
        bot.order.append('helper')

    async def work(ctx):
        await bot.body(ctx)

    command = Early(work, name='work', max_concurrency=limiter)
    bot.add_command(command)
    # 1 runs all the time, so it would be noticed if a slot were given back twice
    for user in (1, 2, 3):
        await invoke(bot, kind, 'work', user)
    assert bot.order == ['helper', 1, 'helper', 'helper', 3]
    (semaphore,) = slots(command).values()
    assert semaphore.value == 1
    await end(bot, 3)
    assert semaphore.value == 2
    await end(bot, 1)
    assert slots(command) == {}


@pytest.mark.parametrize('how', ['prepare', 'acquire'])
@text_and_slash
@pytest.mark.asyncio
async def test_prepare_override_may_take_a_slot_for_somebody_else_first(kind, how):
    others = []

    class ForTwo(commands.HybridCommand):
        async def prepare(self, ctx):
            others.append(await make_context(bot, 'work', 2))
            if how == 'prepare':
                await super().prepare(others[0])
            else:
                await self._max_concurrency.acquire(others[0])
            await super().prepare(ctx)

    bot = await FakeBot.create()

    @commands.max_concurrency(1, BucketType.user)
    async def work(ctx):
        await bot.body(ctx)

    command = ForTwo(work, name='work')
    bot.add_command(command)
    await invoke(bot, kind, 'work', 1)
    assert set(slots(command)) == {1, 2}
    await end(bot, 1)
    # The override took the other one, so it has to release that
    assert set(slots(command)) == {2}
    await command._max_concurrency.release(others[0])
    assert slots(command) == {}


@text_and_slash
@pytest.mark.asyncio
async def test_prepare_override_may_take_a_slot_only_for_somebody_else(kind):
    others = []

    class ForAnother(commands.HybridCommand):
        async def prepare(self, ctx):
            others.append(await make_context(bot, 'work', 2))
            await super().prepare(others[0])
            await self._parse_arguments(ctx)

    bot = await FakeBot.create()

    @commands.max_concurrency(1)
    async def work(ctx):
        await bot.body(ctx)

    command = ForAnother(work, name='work')
    bot.add_command(command)
    await invoke(bot, kind, 'work', 1)
    await end(bot, 1)
    # Both count under the same key, but the override took the slot, so it has to release it
    assert len(slots(command)) == 1
    await command._max_concurrency.release(others[0])
    assert slots(command) == {}


@text_and_slash
@pytest.mark.asyncio
async def test_prepare_override_may_acquire_after_a_failed_check(kind):
    class Lenient(commands.HybridCommand):
        async def prepare(self, ctx):
            try:
                await super().prepare(ctx)
            except commands.CheckFailure:
                await self._max_concurrency.acquire(ctx)
                await self._parse_arguments(ctx)

    bot = await FakeBot.create()

    @commands.check(lambda ctx: ctx.author.id != 1)
    @commands.max_concurrency(1)
    async def work(ctx):
        await bot.body(ctx)

    command = Lenient(work, name='work')
    bot.add_command(command)
    for user in (1, 2):
        await invoke(bot, kind, 'work', user)
    assert bot.running == {1}
    await end(bot, 1)
    assert slots(command) == {}


@pytest.mark.parametrize('calls_base', [False, True])
@pytest.mark.parametrize('kind', ['text', 'slash', 'group'])
@pytest.mark.asyncio
async def test_limiter_subclass_may_count_by_itself(kind, calls_base):
    released = []

    class Limiter(commands.MaxConcurrency):
        taken = 0

        async def acquire(self, message):
            if self.taken == self.number:
                raise commands.MaxConcurrencyReached(self.number, self.per)
            self.taken += 1

        async def release(self, message):
            released.append(type(message))
            if calls_base:
                await super().release(message)
            self.taken -= 1

    bot = await FakeBot.create()

    decorator = bot.group if kind == 'group' else bot.hybrid_command

    @decorator(max_concurrency=Limiter(2, per=BucketType.default, wait=False))
    async def work(ctx):
        await bot.body(ctx)

    @work.before_invoke
    async def before(ctx):
        if ctx.author.id == 2:
            raise commands.CommandError

    for user in (1, 2, 3, 4):
        await invoke(bot, kind, 'work', user)
    assert bot.running == {1, 3}
    for user in (1, 3):
        await end(bot, user)
    assert work._max_concurrency.taken == 0
    # The Context if prepare fails, and the message at the end, as always
    assert issubclass(released[0], commands.Context)
    assert released[1:] == [discord.Message] * 2


@pytest.mark.parametrize('by_hand', [False, True])
@text_and_slash
@pytest.mark.asyncio
async def test_ended_invocation_keeps_nothing(kind, by_hand):
    from discord.ext.commands.cooldowns import _invocation

    bot = await FakeBot.create()
    invocations = []

    @bot.hybrid_command()
    @commands.max_concurrency(1)
    async def work(ctx):
        invocations.append(_invocation.get())
        assert invocations[0].command is work
        if by_hand:
            await work._max_concurrency.release(ctx)

    @bot.hybrid_command()
    async def outer(ctx):
        if kind == 'slash':
            await work.app_command._invoke_with_namespace(ctx.interaction, ctx.interaction.namespace)
        else:
            await work.invoke(ctx)

    await invoke(bot, kind, 'outer', 1)
    (ended,) = invocations
    assert (ended.command, ended.ctx, ended.message, ended.slot, ended._previous) == (None,) * 5
    assert bot.errors == []
    assert not work._max_concurrency._slots
    # Neither is it the running one of this task, or of later ones
    assert _invocation.get() is None


@text_and_slash
@pytest.mark.asyncio
async def test_limiter_subclass_that_fails_after_acquiring_gives_the_slot_back(kind):
    class Limiter(commands.MaxConcurrency):
        async def acquire(self, message):
            await super().acquire(message)
            if message.author.id == 1:
                raise commands.CommandError

    bot = await FakeBot.create()

    @bot.hybrid_command(max_concurrency=Limiter(1, per=BucketType.default, wait=False))
    async def work(ctx):
        await bot.body(ctx)

    for user in (1, 2, 3):
        await invoke(bot, kind, 'work', user)
    assert bot.running == {2}
    await end(bot, 2)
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


@pytest.mark.parametrize('kind', ['text', 'group', 'slash'])
@pytest.mark.asyncio
async def test_prepare_override_without_a_slot_frees_none(kind):
    class Privileged(commands.Group if kind == 'group' else commands.HybridCommand):
        async def prepare(self, ctx):
            if ctx.author.id == 2:
                ctx.command = self
                await self._parse_arguments(ctx)
            else:
                await super().prepare(ctx)

    bot = await FakeBot.create()

    @commands.max_concurrency(1)
    async def work(ctx):
        await bot.body(ctx)

    command = Privileged(work, name='work')
    bot.add_command(command)
    for user in (1, 2):
        await invoke(bot, kind, 'work', user)
    assert bot.running == {1, 2}
    await end(bot, 2)
    await invoke(bot, kind, 'work', 3)
    assert bot.running == {1}
    await end(bot, 1)


@pytest.mark.parametrize('with_message', [False, True])
@text_and_slash
@pytest.mark.asyncio
async def test_prepare_override_that_acquires_itself_gives_the_slot_back(kind, with_message):
    bot = await FakeBot.create()

    @commands.max_concurrency(2)
    async def work(ctx):
        await bot.body(ctx)

    command = WrittenOut(work, name='work')
    command.with_message = with_message
    bot.add_command(command)

    @command.before_invoke
    async def before(ctx):
        if ctx.author.id == 2:
            raise commands.CommandError

    # 1 runs all the time, so it would be noticed if a slot were given back twice
    for user in (1, 2, 3):
        await invoke(bot, kind, 'work', user)
    assert bot.running == {1, 3}
    await end(bot, 3)
    for user in (4, 5):
        await invoke(bot, kind, 'work', user)
    assert bot.running == {1, 4}
    for user in (1, 4):
        await end(bot, user)
    assert slots(command) == {}


@pytest.mark.parametrize('cls', [commands.Group, WrittenOutGroup])
@pytest.mark.asyncio
async def test_groups_give_back_their_own_slot_only(cls):
    bot = await FakeBot.create()

    @commands.max_concurrency(2)
    async def work(ctx):
        await bot.body(ctx)

    command = cls(work, name='work')
    bot.add_command(command)
    for user in (1, 2):
        await invoke(bot, 'text', 'work', user)
    (semaphore,) = slots(command).values()
    await end(bot, 1)
    assert semaphore.value == 1
    await end(bot, 2)
    assert slots(command) == {}


@text_and_slash
@pytest.mark.asyncio
async def test_failed_prepare_inside_an_override_that_acquires_itself_keeps_the_slot(kind):
    bot = await FakeBot.create()
    dry_run = False

    @commands.max_concurrency(3)
    async def work(ctx):
        await bot.body(ctx)

    command = WrittenOut(work, name='work')
    bot.add_command(command)

    @command.before_invoke
    async def before(ctx):
        nonlocal dry_run
        if dry_run:
            raise commands.CommandError
        dry_run = True
        with pytest.raises(commands.CommandError):
            await commands.Command.prepare(command, ctx)
        dry_run = False

    for user in (1, 2):
        await invoke(bot, kind, 'work', user)
    (semaphore,) = slots(command).values()
    assert semaphore.value == 1
    await end(bot, 1)
    assert semaphore.value == 2
    await end(bot, 2)
    assert slots(command) == {}


@text_and_slash
@pytest.mark.asyncio
async def test_prepare_override_keeps_the_slot_of_another_limiter(kind):
    other = commands.MaxConcurrency(1, per=BucketType.default, wait=False)
    contexts = []

    class Reserving(commands.HybridCommand):
        async def prepare(self, ctx):
            ctx.command = self
            await other.acquire(ctx)
            contexts.append(ctx)

    bot = await FakeBot.create()

    @commands.max_concurrency(1)
    async def work(ctx): ...

    bot.add_command(Reserving(work, name='work'))
    await invoke(bot, kind, 'work', 1)
    assert other._mapping != {}
    await other.release(contexts[0])
    assert other._mapping == {}


@pytest.mark.parametrize('again', ['super', 'acquire'])
@text_and_slash
@pytest.mark.asyncio
async def test_prepare_override_may_try_again(kind, again):
    class Patient(commands.HybridCommand):
        async def prepare(self, ctx):
            try:
                await super().prepare(ctx)
            except commands.MaxConcurrencyReached:
                await end(bot, 1)
                if again == 'super':
                    await super().prepare(ctx)
                else:
                    await self._max_concurrency.acquire(ctx)
                    await self._parse_arguments(ctx)

    bot = await FakeBot.create()

    @commands.max_concurrency(1)
    async def work(ctx):
        await bot.body(ctx)

    command = Patient(work, name='work')
    bot.add_command(command)
    for user in (1, 2):
        await invoke(bot, kind, 'work', user)
    for _ in range(2):
        await settle()
    assert bot.running == {2}
    await end(bot, 2)
    assert slots(command) == {}


@text_and_slash
@pytest.mark.asyncio
async def test_prepare_override_may_acquire_with_an_equal_message(kind):
    class Refetching(commands.HybridCommand):
        async def prepare(self, ctx):
            ctx.command = self
            assert await self.can_run(ctx)
            # For example from channel.fetch_message
            await self._max_concurrency.acquire(copy.copy(ctx.message))
            await self._parse_arguments(ctx)

    bot = await FakeBot.create()

    @commands.max_concurrency(1)
    async def work(ctx):
        await bot.body(ctx)

    command = Refetching(work, name='work')
    bot.add_command(command)
    for user in (1, 2):
        await invoke(bot, kind, 'work', user)
    assert bot.running == {1}
    await end(bot, 1)
    assert slots(command) == {}


@text_and_slash
@pytest.mark.asyncio
async def test_prepare_override_may_try_again_after_a_failed_hook(kind):
    class Patient(commands.HybridCommand):
        async def prepare(self, ctx):
            try:
                await super().prepare(ctx)
            except commands.CommandError:
                await super().prepare(ctx)

    bot = await FakeBot.create()
    attempts = []

    @commands.max_concurrency(1)
    async def work(ctx):
        await bot.body(ctx)

    command = Patient(work, name='work')
    bot.add_command(command)

    @command.before_invoke
    async def before(ctx):
        attempts.append(ctx.author.id)
        if len(attempts) == 1:
            raise commands.CommandError

    for user in (1, 2):
        await invoke(bot, kind, 'work', user)
    assert attempts == [1, 1]
    assert bot.running == {1}


@text_and_slash
@pytest.mark.asyncio
async def test_prepare_override_may_prepare_another_command_first(kind):
    contexts = []

    class Early(commands.HybridCommand):
        async def prepare(self, ctx):
            await other.prepare(ctx)
            contexts.append(ctx)
            await super().prepare(ctx)

    bot = await FakeBot.create()

    @bot.command()
    @commands.max_concurrency(1)
    async def other(ctx): ...

    @commands.max_concurrency(1)
    async def work(ctx):
        await bot.body(ctx)

    command = Early(work, name='work')
    bot.add_command(command)
    await invoke(bot, kind, 'work', 1)
    await end(bot, 1)
    # Whoever calls prepare directly has to release
    assert slots(command) == {}
    assert slots(other) != {}
    await other._max_concurrency.release(contexts[0])
    assert slots(other) == {}


@pytest.mark.parametrize('cls', ['library', 'written out'])
@text_and_slash
@pytest.mark.asyncio
async def test_prepare_override_may_invoke_another_command_first(kind, cls):
    class Early(commands.HybridCommand if cls == 'library' else WrittenOut):
        async def prepare(self, ctx):
            await other.invoke(ctx)
            await super().prepare(ctx)

    bot = await FakeBot.create()

    @bot.command()
    @commands.max_concurrency(1)
    async def other(ctx):
        bot.order.append('other')

    @commands.max_concurrency(1)
    async def work(ctx):
        await bot.body(ctx)

    command = Early(work, name='work')
    bot.add_command(command)
    await invoke(bot, kind, 'work', 1)
    assert bot.order == ['other', 1]
    assert slots(other) == {}
    await end(bot, 1)
    assert slots(command) == {}


@text_and_slash
@pytest.mark.asyncio
async def test_check_may_prepare_and_release_the_same_context(kind):
    bot = await FakeBot.create()
    checking = False

    @bot.hybrid_command()
    @commands.max_concurrency(3)
    async def work(ctx):
        await bot.body(ctx)

    @work.add_check
    async def check(ctx):
        nonlocal checking
        if ctx.author.id == 2 and not checking:
            checking = True
            await work.prepare(ctx)
            await work._max_concurrency.release(ctx)
            checking = False
        return True

    @work.before_invoke
    async def before(ctx):
        if ctx.author.id == 2 and not checking:
            raise commands.CommandError

    for user in (1, 2):
        await invoke(bot, kind, 'work', user)
    (semaphore,) = slots(work).values()
    assert semaphore.value == 2
    await end(bot, 1)
    assert slots(work) == {}


@text_and_slash
@pytest.mark.asyncio
async def test_refused_invocation_keeps_the_slot_that_its_check_prepared(kind):
    bot = await FakeBot.create()
    contexts = []

    @bot.hybrid_command()
    @commands.max_concurrency(1)
    async def work(ctx):
        await bot.body(ctx)

    @work.add_check
    async def check(ctx):
        if not contexts:
            contexts.append(ctx)
            await work.prepare(ctx)
        return True

    await invoke(bot, kind, 'work', 1)
    assert bot.error_types == [commands.MaxConcurrencyReached]
    assert slots(work) != {}
    await work._max_concurrency.release(contexts[0])
    assert slots(work) == {}


@text_and_slash
@pytest.mark.asyncio
async def test_prepare_during_the_error_handler_takes_a_slot_of_its_own(kind):
    bot = await FakeBot.create()
    handling = asyncio.Event()
    tasks = []
    contexts = []

    @bot.hybrid_command()
    @commands.max_concurrency(1)
    async def work(ctx): ...

    async def prepare_later(ctx):
        await handling.wait()
        await work.prepare(ctx)

    @work.before_invoke
    async def before(ctx):
        if not tasks:
            tasks.append(asyncio.create_task(prepare_later(ctx)))
            contexts.append(ctx)
            raise commands.CommandError

    @work.error
    async def handler(ctx, error):
        handling.set()
        await tasks[0]

    await invoke(bot, kind, 'work', 1)
    # The task holds a slot although the command has ended
    assert slots(work) != {}
    await work._max_concurrency.release(contexts[0])
    assert slots(work) == {}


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
async def test_waiter_that_is_cancelled_before_the_limiter_is_used_again_keeps_the_limit():
    bot = await FakeBot.create()
    for user in (1, 2, 3, 4):
        bot.app.message('hello', user)
    await settle()
    first, second, third, fourth = bot.cached_messages
    limiter = commands.MaxConcurrency(1, per=BucketType.guild, wait=True)
    await limiter.acquire(first)
    waiter = asyncio.create_task(limiter.acquire(second))
    await settle()
    # All of this happens before the cancelled task runs again
    waiter.cancel()
    await limiter.release(first)
    await limiter.acquire(third)
    assert not waiter.done()
    await settle()
    assert waiter.cancelled()
    last = asyncio.create_task(limiter.acquire(fourth))
    await settle()
    assert not last.done()
    await limiter.release(third)
    await last
    await limiter.release(fourth)
    assert limiter._mapping == {}


class OnlyAuthor:
    """Each one is only equal to itself."""

    def __init__(self, message):
        self.author = message.author


class PassesOn(commands.MaxConcurrency):
    """Gives the base class something else than the Context or message that it gets, and maybe several things."""

    def __init__(self, bot, per, acquired, released):
        super().__init__(1, per=per, wait=False)
        self.acquired, self.released = acquired.split(), released.split()
        # The one of user 20
        data = bot.app.message_data('', 20)
        self.other = discord.Message(state=bot._connection, channel=bot.get_channel(int(data['channel_id'])), data=data)

    def get_key(self, message):
        return message.id if isinstance(message, discord.Member) else super().get_key(message)

    def replace(self, message, what):
        if what == 'copy':
            return copy.copy(message.message if isinstance(message, commands.Context) else message)
        return {'same': message, 'author': message.author, 'other': self.other, 'new': OnlyAuthor(message)}[what]

    async def acquire(self, message):
        for what in self.acquired:
            await super().acquire(self.replace(message, what))

    async def release(self, message):
        for what in self.released:
            await super().release(self.replace(message, what))


@pytest.mark.parametrize(
    ('acquired', 'released'),
    [
        ('author', 'author'),
        ('other', 'other'),
        ('new', 'new'),
        ('copy', 'copy'),
        ('copy', 'same'),
        ('same other', 'same other'),
        ('same other', 'other same'),
        ('other same', 'same other'),
        ('other same', 'other same'),
    ],
)
@text_and_slash
@pytest.mark.asyncio
async def test_limiter_subclass_may_pass_on_something_else(kind, acquired, released):
    bot = await FakeBot.create()

    @bot.hybrid_command(max_concurrency=PassesOn(bot, BucketType.user, acquired, released))
    async def work(ctx):
        await bot.body(ctx)

    for _ in range(2):
        await invoke(bot, kind, 'work', 1)
        assert bot.running == {1}
        await end(bot, 1)
        assert slots(work) == {}


@pytest.mark.parametrize('with_message', [False, True])
@pytest.mark.parametrize(('acquired', 'released'), [('other', 'same'), ('copy', 'same'), ('copy', 'copy')])
@text_and_slash
@pytest.mark.asyncio
async def test_release_by_hand_finds_the_slot_that_a_subclass_took_with_another_message(
    kind, acquired, released, with_message
):
    bot = await FakeBot.create()
    limiter = PassesOn(bot, BucketType.default, acquired, released)

    @bot.hybrid_command(max_concurrency=limiter)
    async def work(ctx):
        if ctx.author.id == 1:
            await limiter.release(ctx.message if with_message else ctx)
        await bot.body(ctx)

    for user in (1, 2, 3):
        await invoke(bot, kind, 'work', user)
    assert bot.running == {1, 2}
    # That one has no slot any more
    await end(bot, 1)
    await invoke(bot, kind, 'work', 4)
    assert bot.running == {2}


@pytest.mark.parametrize(('acquired', 'released'), [('other', 'other'), ('copy', 'same')])
@pytest.mark.asyncio
async def test_slot_of_a_direct_prepare_is_found_although_a_subclass_took_it_with_another_message(acquired, released):
    bot = await FakeBot.create()
    limiter = PassesOn(bot, BucketType.default, acquired, released)

    @bot.command(max_concurrency=limiter)
    async def work(ctx): ...

    context = await make_context(bot, 'work', 1)
    await work.prepare(context)
    await limiter.release(context)
    assert slots(work) == {}


@pytest.mark.parametrize('how', ['acquire', 'task', 'prepare', 'command'])
@text_and_slash
@pytest.mark.asyncio
async def test_acquire_of_a_subclass_may_take_a_slot_for_somebody_else(kind, how):
    bot = await FakeBot.create()
    other = await make_context(bot, 'other', 2)

    class Limiter(commands.MaxConcurrency):
        async def acquire(self, message):
            if message.author.id == 1:
                if how == 'acquire':
                    await self.acquire(other)
                elif how == 'task':
                    await asyncio.create_task(self.acquire(other))
                elif how == 'prepare':
                    await limited.prepare(other)
                else:
                    await by_hand.invoke(other)
            await super().acquire(message)

    limiter = Limiter(1, per=BucketType.user, wait=False)

    @commands.command(max_concurrency=limiter)
    async def limited(ctx): ...

    @commands.command()
    async def by_hand(ctx):
        await limiter.acquire(ctx)

    @bot.hybrid_command(max_concurrency=limiter)
    async def work(ctx):
        await bot.body(ctx)

    await invoke(bot, kind, 'work', 1)
    assert set(slots(work)) == {1, 2}
    await limiter.release(other)
    assert set(slots(work)) == {1}
    await end(bot, 1)
    assert slots(work) == {}


@pytest.mark.parametrize('how', ['release', 'task', 'command'])
@pytest.mark.parametrize('place', ['before acquire', 'after acquire', 'before release', 'after release'])
@text_and_slash
@pytest.mark.asyncio
async def test_limiter_subclass_may_release_the_slot_of_somebody_else(kind, place, how):
    bot = await FakeBot.create()
    other = await make_context(bot, 'other', 2)

    class Limiter(commands.MaxConcurrency):
        async def release_other(self, message, here):
            if place == here and message.author.id == 1:
                if how == 'release':
                    await super().release(other)
                elif how == 'task':
                    await asyncio.create_task(super().release(other))
                else:
                    await by_hand.invoke(await make_context(bot, 'by_hand', 3))

        async def acquire(self, message):
            await self.release_other(message, 'before acquire')
            await super().acquire(message)
            await self.release_other(message, 'after acquire')

        async def release(self, message):
            await self.release_other(message, 'before release')
            await super().release(message)
            await self.release_other(message, 'after release')

    limiter = Limiter(1, per=BucketType.user, wait=False)

    @commands.command()
    async def by_hand(ctx):
        await limiter.release(other)

    @bot.hybrid_command(max_concurrency=limiter)
    async def work(ctx):
        await bot.body(ctx)

    await limiter.acquire(other)
    await invoke(bot, kind, 'work', 1)
    assert set(slots(work)) == ({1} if place.endswith('acquire') else {1, 2})
    await end(bot, 1)
    assert slots(work) == {}


@pytest.mark.parametrize('method', ['acquire', 'release'])
@text_and_slash
@pytest.mark.asyncio
async def test_task_that_a_limiter_subclass_started_may_go_on_after_the_end(kind, method):
    bot = await FakeBot.create()
    other = await make_context(bot, 'other', 2)
    ended = asyncio.Event()
    tasks = []

    class Limiter(commands.MaxConcurrency):
        async def acquire(self, message):
            if method == 'acquire' and message.author.id == 1:
                tasks.append(asyncio.create_task(later(weakref.ref(self))))
            await super().acquire(message)

        async def release(self, message):
            if method == 'release' and message.author.id == 1:
                tasks.append(asyncio.create_task(later(weakref.ref(self))))
            await super().release(message)

    async def later(limiter):
        await ended.wait()
        if limiter() is not None:
            await limiter().acquire(other)

    async def use():
        @bot.hybrid_command(max_concurrency=Limiter(1, per=BucketType.user, wait=False))
        async def work(ctx): ...

        await invoke(bot, kind, 'work', 1)
        return work

    work = await use()
    ended.set()
    await tasks[0]
    # The task still has its slot
    assert set(slots(work)) == {2}
    await work._max_concurrency.release(other)
    assert slots(work) == {}

    # The same without the bot, which keeps the command
    ended.clear()
    limiter = Limiter(1, per=BucketType.user, wait=False)
    await commands.Command(work.callback, name='work', max_concurrency=limiter).invoke(await make_context(bot, 'work', 1))
    reference = weakref.ref(limiter)
    del limiter
    gc.collect()
    assert reference() is None
    ended.set()
    await tasks[1]


@text_and_slash
@pytest.mark.asyncio
async def test_limiter_subclass_may_acquire_in_a_task_of_its_own(kind):
    bot = await FakeBot.create()

    class Limiter(commands.MaxConcurrency):
        task = None

        async def acquire(self, message):
            if self.task is None:
                # The first command starts it, and it goes on for the later ones
                self.queue = asyncio.Queue()
                self.task = asyncio.create_task(self.work())
            result = asyncio.get_running_loop().create_future()
            self.queue.put_nowait((message, result))
            await result

        async def work(self):
            while True:
                message, result = await self.queue.get()
                await super().acquire(message)
                result.set_result(None)

    @bot.hybrid_command(max_concurrency=Limiter(1, per=BucketType.user, wait=False))
    async def work(ctx):
        await bot.body(ctx)

    for user in (1, 2):
        await invoke(bot, kind, 'work', user)
    assert set(slots(work)) == {1, 2}
    for user in (2, 1):
        await end(bot, user)
        assert user not in slots(work)
    work._max_concurrency.task.cancel()


@text_and_slash
@pytest.mark.asyncio
async def test_inner_command_without_a_slot_leaves_that_of_the_outer_one(kind):
    bot = await FakeBot.create()

    class Limiter(commands.MaxConcurrency):
        inner = False

        async def acquire(self, message):
            if not self.inner:
                await super().acquire(message)

    limiter = Limiter(1, per=BucketType.default, wait=False)

    @commands.command(max_concurrency=limiter)
    async def inner(ctx): ...

    @bot.hybrid_command(max_concurrency=limiter)
    async def work(ctx):
        limiter.inner = True
        await inner.invoke(ctx)
        limiter.inner = False
        await bot.body(ctx)

    for user in (1, 2):
        await invoke(bot, kind, 'work', user)
    assert bot.running == {1}


@text_and_slash
@pytest.mark.asyncio
async def test_limiter_subclass_may_let_somebody_in_without_a_slot(kind):
    bot = await FakeBot.create()

    class Limiter(commands.MaxConcurrency):
        async def acquire(self, message):
            if message.author.id != 1:
                await super().acquire(message)

    limiter = Limiter(1, per=BucketType.default, wait=False)

    @bot.hybrid_command(max_concurrency=limiter)
    async def work(ctx):
        await bot.body(ctx)

    context = await make_context(bot, 'work', 2)
    await limiter.acquire(context)
    await invoke(bot, kind, 'work', 1)
    assert bot.running == {1}
    await end(bot, 1)
    # That was the slot of somebody else
    await invoke(bot, kind, 'work', 3)
    assert bot.running == set()
    await limiter.release(context)


@text_and_slash
@pytest.mark.asyncio
async def test_second_release_by_hand_leaves_the_slot_that_the_command_took_for_somebody_else(kind):
    bot = await FakeBot.create()
    limiter = commands.MaxConcurrency(2, per=BucketType.default, wait=False)
    other = await make_context(bot, 'other', 4)

    @bot.hybrid_command(max_concurrency=limiter)
    async def work(ctx):
        if ctx.author.id == 1:
            await limiter.acquire(other)
            await limiter.release(ctx)
            await limiter.release(ctx)
        await bot.body(ctx)

    for user in (1, 2, 3):
        await invoke(bot, kind, 'work', user)
    assert bot.running == {1, 2}
    await limiter.release(other)


@text_and_slash
@pytest.mark.asyncio
async def test_limiter_subclass_may_use_another_limiter(kind):
    bot = await FakeBot.create()
    everybody = commands.MaxConcurrency(2, per=BucketType.default, wait=False)

    class Both(commands.MaxConcurrency):
        async def acquire(self, message):
            await super().acquire(message)
            try:
                await everybody.acquire(message)
            except commands.MaxConcurrencyReached:
                await super().release(message)
                raise

        async def release(self, message):
            await everybody.release(message)
            await super().release(message)

    @bot.hybrid_command(max_concurrency=Both(1, per=BucketType.user, wait=False))
    async def work(ctx):
        await bot.body(ctx)

    for user in (1, 1, 2, 3):
        await invoke(bot, kind, 'work', user)
    assert bot.running == {1, 2}
    assert set(slots(work)) == {1, 2}
    await end(bot, 1)
    await invoke(bot, kind, 'work', 3)
    assert bot.running == {2, 3}
    for user in (2, 3):
        await end(bot, user)
    assert everybody._mapping == {}


@text_and_slash
@pytest.mark.asyncio
async def test_late_slot_is_given_back_once(kind):
    bot = await FakeBot.create()
    holder, other = await make_context(bot, 'work', 2), await make_context(bot, 'work', 3)
    tasks = []

    class Limiter(commands.MaxConcurrency):
        async def acquire(self, message):
            if message.author.id == 1:
                await super().acquire(other)
            await super().acquire(message)

    class Shielded(commands.HybridCommand):
        async def prepare(self, ctx):
            tasks.append(asyncio.current_task())
            await asyncio.shield(asyncio.ensure_future(super().prepare(ctx)))

    async def work(ctx): ...

    limiter = Limiter(2, per=BucketType.default, wait=True)
    bot.add_command(Shielded(work, name='work', max_concurrency=limiter))
    await limiter.acquire(holder)
    await invoke(bot, kind, 'work', 1)
    tasks[0].cancel()
    await settle()
    # The command has ended, and its protected task gets the slot only now
    await limiter.release(holder)
    await settle()
    (semaphore,) = limiter._mapping.values()
    # The slot for the other user is still taken
    assert semaphore.value == 1
    await limiter.release(other)
    assert limiter._mapping == {}


@text_and_slash
@pytest.mark.asyncio
async def test_task_of_a_prepare_override_may_take_a_slot_for_somebody_else_meanwhile(kind):
    bot = await FakeBot.create()
    limiter = commands.MaxConcurrency(1, per=BucketType.user, wait=True)
    first, other = await make_context(bot, 'work', 1), await make_context(bot, 'work', 2)
    tasks = []

    async def take():
        # The library already waits for the slot of the command
        await settle()
        await limiter.acquire(other)

    class Work(commands.HybridCommand):
        async def prepare(self, ctx):
            tasks.append(asyncio.create_task(take()))
            await super().prepare(ctx)

    async def work(ctx): ...

    bot.add_command(Work(work, name='work', max_concurrency=limiter))
    await limiter.acquire(first)
    await limiter.acquire(other)
    await invoke(bot, kind, 'work', 1)
    await settle()
    await limiter.release(first)
    await limiter.release(other)
    await settle()
    # The command is over, and the task still has its slot
    assert tasks[0].done()
    assert list(limiter._mapping) == [2]
    await limiter.release(other)
    assert limiter._mapping == {}


@pytest.mark.asyncio
async def test_limiter_accepts_messages():
    bot = await FakeBot.create()
    bot.app.message('hello', 1)
    await settle()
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
async def test_limiter_accepts_other_objects():
    # They have what the key needs, but cannot be referenced weakly
    source = SimpleNamespace(guild=SimpleNamespace(id=1))
    limiter = commands.MaxConcurrency(1, per=BucketType.guild, wait=False)
    await limiter.acquire(source)
    with pytest.raises(commands.MaxConcurrencyReached):
        await limiter.acquire(source)
    await limiter.release(source)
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


@pytest.mark.parametrize('place', ['above', 'below', 'add_check'])
@pytest.mark.asyncio
async def test_update_keeps_the_cooldown_of_the_app_command(place):
    bot = await FakeBot.create()
    cooldown = app_commands.checks.cooldown(1, 60)

    async def work(ctx):
        bot.order.append(ctx.author.id)

    if place == 'below':
        cooldown(work)
    command = bot.hybrid_command()(work)
    if place == 'above':
        cooldown(command)
    elif place == 'add_check':
        command.app_command.add_check(lambda interaction: bot.order != [1])
    await invoke(bot, 'slash', 'work', 1)
    command.update(help='new')
    await invoke(bot, 'slash', 'work', 1)
    assert bot.order == [1]
    assert len(bot.errors) == 1


@pytest.mark.asyncio
async def test_update_keeps_the_checks_of_the_fallback_of_a_group():
    bot = await FakeBot.create()

    @bot.hybrid_group(fallback='run')
    async def work(ctx):
        bot.order.append(ctx.author.id)

    work.app_command.get_command('run').add_check(lambda interaction: bot.order != [1])
    await invoke(bot, 'slash', 'work run', 1)
    work.update(help='new')
    bot.remove_command('work')
    bot.add_command(work)
    await invoke(bot, 'slash', 'work run', 1)
    assert bot.order == [1]
    assert len(bot.errors) == 1


@pytest.mark.parametrize('cls', [commands.Command, WrittenOut])
@pytest.mark.asyncio
async def test_update_can_replace_the_limits(cls):
    bot = await FakeBot.create()

    @commands.max_concurrency(1, wait=True)
    @commands.cooldown(1, 60, BucketType.user)
    @bot.command(cls=cls)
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


@pytest.mark.asyncio
async def test_update_does_not_replace_the_limits_of_decorators_below():
    bot = await FakeBot.create()

    # The ones above the command are in use, and update has to keep these
    @commands.max_concurrency(1, BucketType.user)
    @commands.cooldown(1, 60, BucketType.user)
    @bot.command()
    @commands.max_concurrency(3)
    @commands.cooldown(3, 60)
    async def work(ctx):
        await bot.body(ctx)

    await invoke(bot, 'text', 'work', 1)
    work.update(cooldown=None)
    work.update(max_concurrency=commands.MaxConcurrency(2, per=BucketType.default, wait=False))
    await invoke(bot, 'text', 'work', 2)
    assert bot.running == {1, 2}
    await invoke(bot, 'text', 'work', 1)
    await end(bot, 1)
    await invoke(bot, 'text', 'work', 1)
    assert bot.error_types == [commands.MaxConcurrencyReached, commands.CommandOnCooldown]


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
        copies = [
            getattr(Limited, name),
            original,
            getattr(second, name),
            original.copy(),
            original.copy(),
            original.copy().copy(),
        ]
        assert len({id(copy._buckets) for copy in copies}) == len(copies)
        assert len({id(copy._buckets._cooldown) for copy in copies if copy._buckets.valid}) in (0, len(copies))
        assert len({id(copy._max_concurrency) for copy in copies if copy._max_concurrency}) in (0, len(copies))


class LabelledLimiter(commands.MaxConcurrency):
    """Its constructor can be called like the one of the base class, but then the label is lost."""

    def __init__(self, number, *, per, wait, label='default'):
        super().__init__(number, per=per, wait=wait)
        self.label = label


class LabelledMapping(commands.CooldownMapping):
    def __init__(self, original, type, *, label='default'):
        super().__init__(original, type)
        self.label = label


class LabelledDynamicMapping(commands.DynamicCooldownMapping):
    """Its constructor cannot be called like the one of the base class."""

    def __init__(self, label):
        super().__init__(lambda ctx: None, BucketType.user)
        self.label = label


def test_copies_of_limiter_subclasses_keep_their_attributes():
    class Cog(commands.Cog):
        @commands.command(
            max_concurrency=LabelledLimiter(2, per=BucketType.user, wait=True, label='x'),
            cooldown=LabelledMapping(commands.Cooldown(1, 60), BucketType.user, label='x'),
        )
        async def fixed(self, ctx): ...

        @commands.command(cooldown=LabelledDynamicMapping('x'))
        async def dynamic(self, ctx): ...

    first, second = Cog(), Cog()
    for a, b, cls in (
        (first.fixed._max_concurrency, second.fixed._max_concurrency, LabelledLimiter),
        (first.fixed._buckets, second.fixed._buckets, LabelledMapping),
        (first.dynamic._buckets, second.dynamic._buckets, LabelledDynamicMapping),
    ):
        assert a is not b
        assert type(a) is type(b) is cls
        assert a.label == b.label == 'x'
    limiters = first.fixed._max_concurrency, second.fixed._max_concurrency
    assert [(limiter.number, limiter.per, limiter.wait) for limiter in limiters] == [(2, BucketType.user, True)] * 2
    assert limiters[0]._mapping is not limiters[1]._mapping
    assert limiters[0]._slots is not limiters[1]._slots
    assert first.fixed._buckets._cache is not second.fixed._buckets._cache
    assert first.fixed._buckets._cooldown is not second.fixed._buckets._cooldown


def test_limiter_subclasses_can_override_copy():
    class Limiter(commands.MaxConcurrency):
        def copy(self):
            return self

    class Mapping(commands.CooldownMapping):
        def copy(self):
            return self

    limiter = Limiter(1, per=BucketType.default, wait=False)
    mapping = Mapping(commands.Cooldown(1, 60), BucketType.default)

    class Cog(commands.Cog):
        @commands.command(max_concurrency=limiter, cooldown=mapping)
        async def work(self, ctx): ...

    for command in (Cog().work, Cog().work.copy()):
        assert command._max_concurrency is limiter
        assert command._buckets is mapping


@pytest.mark.parametrize('place', ['above', 'below', 'as an argument'])
def test_limits_of_a_command_beat_command_attrs(place):
    cooldown = commands.CooldownMapping.from_cooldown(5, 3, BucketType.guild)
    limiter = commands.MaxConcurrency(3, per=BucketType.guild, wait=False)
    attributes = {
        'cooldown': commands.CooldownMapping.from_cooldown(1, 100, BucketType.user),
        'max_concurrency': commands.MaxConcurrency(7, per=BucketType.default, wait=False),
        'help': 'of the cog',
    }

    def limit(x):
        return commands.cooldown(5, 3, BucketType.guild)(commands.max_concurrency(3, BucketType.guild)(x))

    async def own(self, ctx): ...

    if place == 'above':
        command = limit(commands.command(help='own')(own))
    elif place == 'below':
        command = commands.command(help='own')(limit(own))
    else:
        command = commands.command(help='own', cooldown=cooldown, max_concurrency=limiter)(own)

    class Cog(commands.Cog, command_attrs=attributes):
        work = command

        @commands.command()
        async def plain(self, ctx): ...

    def limits(command):
        bucket = command._buckets._cooldown
        return command.help, bucket.rate, bucket.per, command._buckets.type, command._max_concurrency.number

    cog = Cog()
    # A command's own help beats the one of the cog, too
    assert limits(cog.own) == ('own', 5, 3, BucketType.guild, 3)
    assert limits(cog.plain) == ('of the cog', 1, 100, BucketType.user, 7)


@pytest.mark.parametrize('within', ['copy', 'cog', 'cog with command_attrs'])
def test_copies_do_not_have_limits_that_update_removed(within):
    async def callback(self, ctx): ...

    command = commands.command(
        cooldown=commands.CooldownMapping.from_cooldown(1, 60, BucketType.user),
        max_concurrency=commands.MaxConcurrency(1, per=BucketType.user, wait=False),
    )(callback)
    command.update(cooldown=None, max_concurrency=None)
    if within == 'copy':
        copied = command.copy()
    else:
        attributes = {'hidden': True} if within == 'cog with command_attrs' else {}

        class Cog(commands.Cog, command_attrs=attributes):
            work = command

        copied = Cog().callback
        assert copied.hidden == bool(attributes)
    assert copied is not command
    assert copied._max_concurrency is None
    assert not copied._buckets.valid


@pytest.mark.parametrize('limit', ['cooldown', 'max_concurrency'])
@pytest.mark.asyncio
async def test_commands_of_a_copied_group_go_on_sharing_a_limit(limit):
    if limit == 'cooldown':
        shared = {limit: commands.CooldownMapping.from_cooldown(1, 60, BucketType.default)}
        error = commands.CommandOnCooldown
    else:
        shared = {limit: commands.MaxConcurrency(1, per=BucketType.default, wait=False)}
        error = commands.MaxConcurrencyReached
    first, second = await FakeBot.create(), await FakeBot.create()

    async def callback(ctx):
        await ctx.bot.body(ctx)

    group = first.group(name='group', invoke_without_command=True, **shared)(callback)
    group.command(name='child', aliases=['alias'], **shared)(callback)
    nested = group.group(name='nested', invoke_without_command=True)(callback)
    nested.command(name='child', **shared)(callback)
    second.add_command(group.copy())
    # The two groups do not limit each other
    for bot in (first, second):
        await invoke(bot, 'text', 'group nested child', 1)
        await invoke(bot, 'text', 'group nested', 2)
        for user, name in ((3, 'group'), (4, 'group child')):
            await invoke(bot, 'text', name, user)
        assert bot.running == {1, 2}
        assert bot.error_types == [error, error]


def test_limiters_that_are_gone_do_not_share_a_copy():
    from discord.ext.commands.cooldowns import _copy_limiter, _share_limiters

    with _share_limiters():
        # Python can give the next one the id of the last one
        copies = [_copy_limiter(commands.MaxConcurrency(1, per=BucketType.default, wait=False)) for _ in range(3)]
    assert len({id(copy) for copy in copies}) == 3


def test_limit_that_commands_share_is_copied_once():
    class Limiter(commands.MaxConcurrency):
        copies = 0

        def copy(self):
            Limiter.copies += 1
            return super().copy()

    async def callback(ctx): ...

    limiter = Limiter(1, per=BucketType.default, wait=False)
    group = commands.Group(callback, name='group', max_concurrency=limiter)
    for name in ('first', 'second'):
        group.command(name=name, max_concurrency=limiter)(callback)
    group.copy()
    assert Limiter.copies == 1


def test_group_with_a_renamed_command_can_be_copied():
    async def callback(ctx): ...

    group = commands.Group(callback, name='group')
    command = commands.Command(
        callback, name='old', max_concurrency=commands.MaxConcurrency(1, per=BucketType.user, wait=False)
    )
    command.name = 'new'
    group.add_command(command)
    # A copy has the name that the command was created with
    (copied,) = group.copy().commands
    assert copied.name == 'old'
    assert copied._max_concurrency is not command._max_concurrency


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


@pytest.mark.parametrize('given', ['as an argument', 'with command_attrs'])
@pytest.mark.asyncio
async def test_commands_can_share_a_slot_on_purpose(given):
    limiter = commands.MaxConcurrency(1, per=BucketType.default, wait=False)
    in_class, in_command = (
        ({'command_attrs': {'max_concurrency': limiter}}, {})
        if given == 'with command_attrs'
        else ({}, {'max_concurrency': limiter})
    )

    class Cog(commands.Cog, **in_class):
        @commands.command(**in_command)
        async def first(self, ctx):
            await ctx.bot.body(ctx)

        @commands.command(**in_command)
        async def second(self, ctx):
            await ctx.bot.body(ctx)

    # The instances of the cog do not share it
    for _ in range(2):
        bot = await FakeBot.create()
        await bot.add_cog(Cog())
        await invoke(bot, 'text', 'first', 1)
        await invoke(bot, 'text', 'second', 2)
        assert bot.running == {1}
        assert bot.error_types == [commands.MaxConcurrencyReached]


@pytest.mark.asyncio
async def test_copy_of_a_command_outside_of_cogs_has_its_own_slots():
    first, second = await FakeBot.create(), await FakeBot.create()

    @first.command()
    @commands.max_concurrency(1)
    async def work(ctx):
        await ctx.bot.body(ctx)

    second.add_command(work.copy())
    for bot in (first, second):
        await invoke(bot, 'text', 'work', 1)
        assert bot.running == {1}


@pytest.mark.asyncio
async def test_copy_of_a_command_counts_its_own_uses():
    first, second = await FakeBot.create(), await FakeBot.create()

    @first.command()
    @commands.cooldown(2, 60, BucketType.user)
    async def work(ctx):
        ctx.bot.order.append(ctx.author.id)

    # The copy begins with the use before it, and knows nothing about later ones
    await invoke(first, 'text', 'work', 1)
    second.add_command(work.copy())
    for bot in (first, second):
        for _ in range(2):
            await invoke(bot, 'text', 'work', 1)
        assert bot.error_types == [commands.CommandOnCooldown]
    assert first.order == [1, 1]
    assert second.order == [1]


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
async def test_app_commands_of_a_cog_have_their_own_cooldowns():
    class Cog(commands.Cog):
        @app_commands.command(description='...')
        @app_commands.checks.cooldown(1, 60)
        async def first(self, interaction):
            await use(interaction)

        @app_commands.command(description='...')
        @app_commands.checks.cooldown(1, 60)
        async def second(self, interaction):
            await use(interaction)

    bot = await FakeBot.create()
    await bot.add_cog(Cog())
    for name in ('first', 'second', 'first', 'second'):
        await invoke(bot, 'slash', name, 1)
    assert bot.order == ['first', 'second']


def test_copy_of_an_app_command_without_its_cog_has_no_cooldown_state():
    class Cog(commands.Cog):
        @app_commands.command(description='...')
        async def work(self, interaction): ...

    cog = Cog()
    assert cog.work._cooldowns is cog.__discord_app_commands_cooldowns__
    copied = cog.work._copy_with(parent=None, binding=None, bindings={cog: None}, set_on_binding=False)
    assert copied.binding is None
    assert copied._cooldowns is None


@pytest.mark.asyncio
async def test_updated_hybrid_command_that_is_added_again_keeps_the_cooldown_of_its_app_command():
    bot = await FakeBot.create()
    await bot.add_cog(AppLimited())
    command = bot.get_command('hybrid')
    await invoke(bot, 'slash', 'hybrid', 1)
    command.update(help='new')
    bot.remove_command('hybrid')
    bot.add_command(command)
    assert bot.tree.get_command('hybrid') is command.app_command
    await invoke(bot, 'slash', 'hybrid', 1)
    assert bot.order == ['hybrid']


@pytest.mark.asyncio
async def test_updated_hybrid_group_that_is_added_again_keeps_the_cooldown_of_its_fallback():
    class Cog(commands.Cog):
        @commands.hybrid_group(fallback='run')
        @app_commands.checks.cooldown(1, 60)
        async def work(self, ctx):
            ctx.bot.order.append(ctx.author.id)

    bot = await FakeBot.create()
    cog = Cog()
    await bot.add_cog(cog)
    await invoke(bot, 'slash', 'work run', 1)
    cog.work.update(help='new')
    bot.remove_command('work')
    bot.add_command(cog.work)
    await invoke(bot, 'slash', 'work run', 1)
    assert bot.order == [1]


@pytest.mark.parametrize(
    'name, off, on',
    [
        ('hybrid', {'with_app_command': False}, {'with_app_command': True}),
        ('bridge main', {'with_app_command': False}, {'with_app_command': True}),
        ('bridge main', {'fallback': None}, {'fallback': 'main'}),
    ],
)
@pytest.mark.asyncio
async def test_new_slash_half_has_the_cooldown_of_its_cog(name, off, on):
    """Command.update can take the slash half of a hybrid command away, and build a new one."""

    async def add(cog):
        bot = await FakeBot.create()
        command = getattr(cog, name.split()[0])
        command.update(**off)
        command.update(**on)
        await bot.add_cog(cog)
        return bot

    cog = AppLimited()
    bot = await FakeBot.create()
    await bot.add_cog(cog)
    await invoke(bot, 'slash', name, 1)
    await bot.remove_cog('AppLimited')
    # The cog remembers who used the command
    again = await add(cog)
    await invoke(again, 'slash', name, 1)
    await invoke(again, 'slash', name, 2)
    assert bot.order == again.order == [name]
    # Another cog has nothing to do with that, and neither have commands without a cog
    other = await add(AppLimited())
    await invoke(other, 'slash', name, 1)
    await invoke(other, 'slash', name, 1)
    assert other.order == [name]


@pytest.mark.parametrize('name', ['hybrid', 'bridge main'])
@pytest.mark.asyncio
async def test_new_slash_half_has_the_cooldown_of_its_cog_while_the_cog_stays(name):
    bot = await FakeBot.create()
    await bot.add_cog(cog := AppLimited())
    command = getattr(cog, name.split()[0])
    await invoke(bot, 'slash', name, 1)
    bot.remove_command(command.name)
    command.update(with_app_command=False)
    command.update(with_app_command=True)
    bot.add_command(command)
    for user in (1, 2, 2):
        await invoke(bot, 'slash', name, user)
    assert bot.order == [name, name]


@pytest.mark.asyncio
async def test_new_fallback_has_the_cooldown_of_its_cog():
    class Cog(commands.Cog):
        @commands.hybrid_group()
        @app_commands.checks.cooldown(1, 60)
        async def work(self, ctx):
            await use(ctx.interaction)

    bots = [await FakeBot.create() for _ in range(2)]
    for bot in bots:
        cog = Cog()
        cog.work.update(fallback='run')
        await bot.add_cog(cog)
        for user in (1, 1):
            await invoke(bot, 'slash', 'work run', user)
    assert [bot.order for bot in bots] == [['work run']] * 2


def test_hybrid_command_that_gets_another_cog_has_its_cooldowns():
    @commands.hybrid_command()
    @limited
    async def work(ctx): ...

    assert work.app_command._cooldowns is None
    for cog in (commands.Cog(), commands.Cog()):
        work.cog = cog
        assert work.app_command.binding is cog
        assert work.app_command._cooldowns is cog.__discord_app_commands_cooldowns__
    work.cog = None
    assert work.app_command._cooldowns is None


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
            accepted.append(sent(ctx.message))

        if check:
            work.add_check(lambda ctx: check(ctx.message))
    else:

        @bot.tree.command(description='...')
        @app_commands.checks.cooldown(1, 60)
        @app_commands.check(check or (lambda interaction: True))
        async def work(interaction):
            accepted.append(sent(interaction))

    return accepted


def add_dynamic(bot, kind):
    """A command with a cooldown of 10 seconds for a use of second 0, and of 60 seconds for later ones."""
    accepted, made = [], []

    def factory(source):
        source = source if kind == 'slash' else source.message
        made.append(commands.Cooldown(1, 10 if sent(source) == 0 else 60))
        return made[-1]

    if kind == 'text':

        @bot.command()
        @commands.dynamic_cooldown(factory, BucketType.user)
        async def work(ctx):
            accepted.append(sent(ctx.message))

    else:

        @bot.tree.command(description='...')
        @app_commands.checks.dynamic_cooldown(factory)
        async def work(interaction):
            accepted.append(sent(interaction))

    return accepted, made


@text_and_slash
@pytest.mark.asyncio
async def test_refused_use_does_not_keep_an_expired_dynamic_cooldown(kind):
    bot = await FakeBot.create()
    accepted, _ = add_dynamic(bot, kind)
    for at in (0, 9, 11, 25, 70, 72):
        await invoke(bot, kind, 'work', 1, at=at)
    assert accepted == [0, 11, 72]


@text_and_slash
@pytest.mark.asyncio
async def test_use_after_a_reset_gets_a_new_dynamic_cooldown(kind):
    bot = await FakeBot.create()
    accepted, made = add_dynamic(bot, kind)
    await invoke(bot, kind, 'work', 1, at=0)
    made[0].reset()
    for at in (3, 20):
        await invoke(bot, kind, 'work', 1, at=at)
    assert accepted == [0, 3]
    assert [cooldown.per for cooldown in made] == [10, 60]


@pytest.mark.asyncio
async def test_reset_for_a_message_without_a_cooldown_ends_the_old_one():
    bot = await FakeBot.create()
    accepted, ready = [], asyncio.Event()

    def factory(ctx):
        return None if sent(ctx.message) == 12 else commands.Cooldown(1, 10)

    @bot.command()
    @commands.dynamic_cooldown(factory, BucketType.user)
    async def work(ctx):
        accepted.append(sent(ctx.message))

    @work.add_check
    async def check(ctx):
        if sent(ctx.message) == 5:
            await ready.wait()
        return True

    # The refused use of second 4 makes the limiter keep the cooldown until second 14
    for at in (0, 4, 5):
        await invoke(bot, 'text', 'work', 1, at=at)
    bot.app.wait_until(12)
    data = bot.app.message_data('!work', 1, at=12)
    message = discord.Message(state=bot._connection, channel=bot.get_channel(int(data['channel_id'])), data=data)
    work.reset_cooldown(await bot.get_context(message))
    ready.set()
    await settle()
    assert accepted == [0, 5]


@text_and_slash
@pytest.mark.asyncio
async def test_cooldowns_that_are_long_over_are_not_kept(kind):
    class Cooldown(commands.Cooldown):
        """Unlike the one of the library, this can be referenced weakly."""

    made = []

    def factory(source):
        cooldown = Cooldown(1, 60)
        made.append(weakref.ref(cooldown))
        return cooldown

    bot = await FakeBot.create()
    if kind == 'text':

        @bot.command()
        @commands.dynamic_cooldown(factory, BucketType.user)
        async def work(ctx): ...

    else:

        @bot.tree.command(description='...')
        @app_commands.checks.dynamic_cooldown(factory)
        async def work(interaction): ...

    await invoke(bot, kind, 'work', 1, at=0)
    await invoke(bot, kind, 'work', 2, at=200)
    gc.collect()
    assert [cooldown() is None for cooldown in made] == [True, False]


@text_and_slash
@pytest.mark.asyncio
async def test_one_use_is_accepted_when_the_cooldown_ends(kind):
    bot = await FakeBot.create()
    accepted = add_limited(bot, kind)
    for at in (0, 59, 60, 60, 60, 61, 119, 120):
        await invoke(bot, kind, 'work', 1, at=at)
    assert accepted == [0, 60, 120]


@text_and_slash
@pytest.mark.asyncio
async def test_use_at_the_end_of_a_dynamic_cooldown_gets_its_own_length(kind):
    """The use of second 0 gets a cooldown of 10 seconds, and later ones get 60 seconds."""
    bot = await FakeBot.create()
    accepted = []

    def per(source):
        return 10 if sent(source) == 0 else 60

    if kind == 'text':

        @bot.command()
        @commands.dynamic_cooldown(lambda ctx: commands.Cooldown(1, per(ctx.message)), BucketType.user)
        async def work(ctx):
            accepted.append(sent(ctx.message))

    else:

        @bot.tree.command(description='...')
        @app_commands.checks.dynamic_cooldown(lambda interaction: app_commands.Cooldown(1, per(interaction)))
        async def work(interaction):
            accepted.append(sent(interaction))

    for at in (0, 10, 25, 69, 70):
        await invoke(bot, kind, 'work', 1, at=at)
    assert accepted == [0, 10, 70]


@pytest.mark.asyncio
async def test_cooldown_without_uses_and_length_refuses():
    bot = await FakeBot.create()

    @bot.command()
    @commands.cooldown(0, 0)
    async def work(ctx):
        await bot.body(ctx)

    await invoke(bot, 'text', 'work', 1)
    assert bot.order == []
    assert bot.error_types == [commands.CommandOnCooldown]


@pytest.mark.parametrize(('earlier', 'other'), [((0,), 60), ((0, 30), 61)])
@text_and_slash
@pytest.mark.asyncio
async def test_use_of_somebody_else_does_not_end_the_cooldown_for_a_use_that_waits(kind, earlier, other):
    bot = await FakeBot.create()
    ready = asyncio.Event()

    async def check(source):
        if sent(source) == 59:
            await ready.wait()
        return True

    accepted = add_limited(bot, kind, check)
    for at in earlier:
        await invoke(bot, kind, 'work', 1, at=at)
    await invoke(bot, kind, 'work', 1, at=59)
    await invoke(bot, kind, 'work', 2, at=other)
    # The use of second 59 goes on only now
    ready.set()
    await settle()
    assert accepted == [0, other]


@text_and_slash
@pytest.mark.asyncio
async def test_late_old_message_does_not_end_the_cooldown(kind):
    bot = await FakeBot.create()
    slow = asyncio.Event()

    async def check(source):
        if sent(source) == 0:
            await slow.wait()
        return True

    accepted = add_limited(bot, kind, check)
    await invoke(bot, kind, 'work', 1, at=0)
    await invoke(bot, kind, 'work', 1, at=50)
    slow.set()
    await settle()
    await invoke(bot, kind, 'work', 1, at=61)
    assert accepted == [50]


@pytest.mark.parametrize('query', ['is_on_cooldown', 'get_cooldown_retry_after', 'reset_cooldown'])
@pytest.mark.asyncio
async def test_asking_for_the_cooldown_does_not_depend_on_the_local_clock(query):
    bot = await FakeBot.create()
    accepted = add_limited(bot, 'text')
    answers = []

    @bot.command()
    async def ask(ctx):
        with wall(lambda: ctx.message.created_at.timestamp() + 2):
            answers.append(getattr(bot.get_command('work'), query)(ctx))

    await invoke(bot, 'text', 'work', 1, at=0)
    # Resetting the cooldown of user 2 does not reset the one of user 1
    await invoke(bot, 'text', 'ask', 2 if query == 'reset_cooldown' else 1, at=59)
    await invoke(bot, 'text', 'work', 1, at=59)
    assert accepted == [0]
    assert answers == [{'is_on_cooldown': True, 'get_cooldown_retry_after': 1.0, 'reset_cooldown': None}[query]]


@pytest.mark.parametrize('query', ['is_on_cooldown', 'get_cooldown_retry_after'])
@pytest.mark.asyncio
async def test_asking_for_the_cooldown_changes_nothing(query):
    bot = await FakeBot.create()
    accepted = add_limited(bot, 'text')
    work = bot.get_command('work')
    answers = []

    @bot.command()
    async def ask(ctx):
        answers.append(getattr(work, query)(ctx))

    late = asyncio.Event()

    @bot.event
    async def on_message(message):
        if sent(message) == 60:
            await late.wait()
        await bot.process_commands(message)

    await invoke(bot, 'text', 'ask', 1, at=0)
    assert work._buckets._cache == {}
    await invoke(bot, 'text', 'work', 1, at=1)
    await invoke(bot, 'text', 'work', 1, at=31)
    await invoke(bot, 'text', 'work', 1, at=60)
    await invoke(bot, 'text', 'ask', 1, at=62)
    # The message that was sent at 60 seconds is handled late
    late.set()
    await settle()
    assert accepted == [1]
    assert answers == [0, 0]


@pytest.mark.asyncio
async def test_edited_message_is_measured_by_the_time_of_its_edit():
    bot = await FakeBot.create()
    accepted = add_limited(bot, 'text')

    @bot.event
    async def on_message_edit(before, after):
        await bot.process_commands(after)

    await invoke(bot, 'text', 'work', 1, at=0)
    for written, edits in ((10, (59, 61)), (62, (119, 122))):
        messages = [bot.app.message('work', 1, at=written) for _ in edits]
        for message, edited in zip(messages, edits):
            bot.app.edit(message, '!work', at=edited)
            await settle()
    assert accepted == [0, 10, 62]


@pytest.mark.asyncio
async def test_message_that_waited_is_measured_by_the_time_it_was_sent():
    bot = await FakeBot.create()

    @bot.command()
    @commands.cooldown(1, 60)
    @commands.max_concurrency(1, wait=True)
    async def work(ctx):
        await bot.body(ctx)

    await invoke(bot, 'text', 'work', 1, at=0)
    await invoke(bot, 'text', 'work', 2, at=1)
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
@pytest.mark.parametrize('end', [1, 10])
@pytest.mark.asyncio
async def test_dynamic_cooldown_that_expired_while_waiting_is_not_used(slow, end):
    """The use of second 0 gets a cooldown of 1 second, and later ones get 60 seconds. It is over at second 1."""
    bot = await FakeBot.create()
    first, second = asyncio.Event(), asyncio.Event()
    accepted = []

    async def key(interaction):
        if slow == 'key' and sent(interaction) == end:
            await second.wait()
        return 1

    async def factory(interaction):
        if sent(interaction) == 0:
            await first.wait()
            return app_commands.Cooldown(1, 1)
        if slow == 'factory' and sent(interaction) == end:
            await second.wait()
        return app_commands.Cooldown(1, 60)

    @bot.tree.command(description='...')
    @app_commands.checks.dynamic_cooldown(factory, key=key)
    async def work(interaction):
        accepted.append(sent(interaction))

    for at in (0, end):
        await invoke(bot, 'slash', 'work', 1, at=at)
    for event in (first, second):
        event.set()
        await settle()
    await invoke(bot, 'slash', 'work', 1, at=12)
    assert accepted == [0, end]


@pytest.mark.asyncio
async def test_dynamic_cooldown_of_none_accepts_although_another_use_has_one():
    bot = await FakeBot.create()
    accepted = []
    ready = asyncio.Event()

    async def factory(interaction):
        await ready.wait()
        return app_commands.Cooldown(1, 60) if sent(interaction) == 0 else None

    @bot.tree.command(description='...')
    @app_commands.checks.dynamic_cooldown(factory)
    async def work(interaction):
        accepted.append(sent(interaction))

    for at in (0, 1):
        await invoke(bot, 'slash', 'work', 1, at=at)
    ready.set()
    await settle()
    assert accepted == [0, 1]
