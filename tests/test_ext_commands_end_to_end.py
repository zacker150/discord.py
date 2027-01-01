"""max_concurrency and cooldowns of bots that are logged in to the fake Discord of tests/fakes on 127.0.0.1.

The library's own websocket and HTTP code carries everything. Each test shows a fix that users of a bot can see.
"""

from __future__ import annotations

import asyncio
import contextlib
import time

from discord import app_commands
from discord.ext import commands
import pytest

from fakes.clock import wall
from fakes.http import Limits, Rest, server
from limits_application import BOT, CATEGORY_B, HIGH_ROLE, LOW_ROLE, USERS, Application, World, sent

BucketType = commands.BucketType


class Online(Application):
    """An application whose bot sends its replies over HTTP."""

    def __init__(self, bot, id, world):
        super().__init__(bot, id, world)
        self.replies = asyncio.Queue()  # what the bot has said

    def mount(self, rest):
        rest.mount(self.api, ('PUT', f'/applications/{self.id}/commands'), auth=True)
        rest.mount(self.api, ('*', rf'/channels/{self.id}\d/messages'), auth=True)
        rest.mount(self.api, ('POST', rf'/interactions/\d+/interaction-{self.id}-\d+/callback'))
        rest.mount(self.api, ('*', f'/webhooks/{self.id}/.*'), interaction=True)

    def publish(self, name, message):
        super().publish(name, message)
        if message['author']['id'] == self.id and message['content']:
            self.replies.put_nowait(message['content'])

    async def replied(self, *texts):
        """Wait for as many replies as `texts`. They are sent by separate requests, so they can come in any order."""
        replies = []
        with contextlib.suppress(asyncio.TimeoutError):
            while len(replies) < len(texts):
                replies.append(await asyncio.wait_for(self.replies.get(), 10))
        assert sorted(replies) == sorted(texts)

    async def settled(self):
        """The bot gets events in order. So when it answers this one, it has seen all earlier ones, and did not reply."""
        self.message('!ping', USERS[-1])
        await self.replied('pong')

    async def finish(self, user, *others):
        """End the command of a user, and wait until the bot has given its slot back."""
        self.bot.gates[user].set()
        await self.replied(f'end {user}', *others)

    @contextlib.asynccontextmanager
    async def online(self):
        async with self.server, self.connected(login=False):
            await self.settled()
            yield self
            await self.settled()
        # A Context falls back to a plain message if it takes the interaction for expired
        assert all(response.accepted for response in self.api.responses.values())


@contextlib.asynccontextmanager
async def discord_with(*bots, ahead=0):
    """Log the bots in, each as an application of its own. `ahead` is how many seconds their clock is ahead."""
    world = World(ahead)
    applications = [Online(bot, 900 + index, world) for index, bot in enumerate(bots)]
    # A bot sleeps in real time until a rate limit is over, so the limits are over 100 times as fast
    limits = Limits.measured(scale=0.01, now=time.monotonic)
    rest = Rest(limits=limits, gateways=[application.gateway for application in applications])
    for application in applications:
        application.mount(rest)
    async with contextlib.AsyncExitStack() as stack:
        stack.enter_context(wall(world.local))
        await stack.enter_async_context(server(rest, now=world.now))
        yield [await stack.enter_async_context(application.online()) for application in applications]


async def say(source, text):
    """Answer a Context or an Interaction. The name of the user is part of the answer."""
    if isinstance(source, commands.Context):
        await source.send(f'{text} {source.author.id}')
    elif source.response.is_done():
        await source.followup.send(f'{text} {source.user.id}')
    else:
        await source.response.send_message(f'{text} {source.user.id}')


async def defer(source):
    """Whoever takes longer than 3 seconds has to do this first. It does nothing for a text command."""
    await (source.defer() if isinstance(source, commands.Context) else source.response.defer())


class Bot(commands.Bot):
    """Errors are replies."""

    def __init__(self):
        super().__init__(**BOT)
        self.gates = {}
        self.add_command(ping)
        self.after_invoke(self.after_work)
        self.tree.error(self.on_tree_error)

    async def setup_hook(self):
        await self.tree.sync()

    async def work(self, ctx):
        """The callback of commands that run until the test calls finish()."""
        gate = self.gates[ctx.author.id] = asyncio.Event()
        await say(ctx, 'start')
        await gate.wait()

    async def after_work(self, ctx):
        # The slot has been given back before the hooks run
        if self.gates.pop(ctx.author.id, None):
            await say(ctx, 'end')

    async def on_command_error(self, ctx, error):
        await say(ctx, type(error).__name__)

    async def on_tree_error(self, interaction, error):
        await say(interaction, type(error).__name__)


@commands.command()
async def ping(ctx):
    await ctx.send('pong')


text_and_slash = pytest.mark.parametrize('kind', ['text', 'slash'])


def add_cooldown(bot, kind, check=lambda source: True):
    """A command 'work' with one use per 60 seconds for each user. 'app' is one without ext.commands."""
    if kind == 'app':

        @bot.tree.command(description='...')
        @app_commands.checks.cooldown(1, 60)
        @app_commands.check(check)
        async def work(interaction):
            await say(interaction, 'done')

    else:

        @bot.hybrid_command()
        @commands.cooldown(1, 60, BucketType.user)
        @commands.check(check)
        async def work(ctx):
            await say(ctx, 'done')


# max_concurrency


@text_and_slash
@pytest.mark.asyncio
async def test_limit_holds_after_somebody_waited(kind):
    bot = Bot()

    @bot.hybrid_command()
    @commands.max_concurrency(1, wait=True)
    async def work(ctx):
        await bot.work(ctx)

    async with discord_with(bot) as (app,):
        app.invoke(kind, 'work', 1)
        await app.replied('start 1')
        app.invoke(kind, 'work', 2)
        await app.settled()
        await app.finish(1, 'start 2')
        app.invoke(kind, 'work', 3)
        await app.settled()
        await app.finish(2, 'start 3')
        await app.finish(3)


@text_and_slash
@pytest.mark.asyncio
async def test_waiting_command_runs_before_a_newer_one(kind):
    bot = Bot()

    async def check(ctx):
        # A slash command gets here before the running one has ended, and a message gets here after that.
        # In both cases, the new command now asks for the slot after it became free and before the waiting one runs
        if ctx.interaction is not None:
            await asyncio.sleep(0)
        return True

    @bot.hybrid_command()
    @commands.max_concurrency(1, wait=True)
    @commands.check(check)
    async def work(ctx):
        await say(ctx, 'start')
        if ctx.author.id < 4:
            # Runs until the user after the next one uses the command
            user = ctx.author.id + 2
            if ctx.interaction is None:
                await bot.wait_for('message', check=lambda message: message.author.id == user)
            else:
                await bot.wait_for('interaction', check=lambda interaction: interaction.user.id == user)

    async with discord_with(bot) as (app,):
        app.invoke(kind, 'work', 1)
        await app.replied('start 1')
        app.invoke(kind, 'work', 2)
        await app.settled()
        app.invoke(kind, 'work', 3)
        await app.replied('start 2')
        await app.settled()  # by now the bot waits for the next message
        app.invoke(kind, 'work', 4)
        await app.replied('start 3')
        await app.settled()  # by now the bot waits for the next message
        app.invoke(kind, 'work', 5)
        await app.replied('start 4', 'start 5')


@pytest.mark.parametrize(
    'reason, error', [('limit', 'MaxConcurrencyReached'), ('check', 'CheckFailure'), ('before_invoke', 'CommandError')]
)
@pytest.mark.asyncio
async def test_failed_slash_command_does_not_free_a_slot(reason, error):
    bot = Bot()

    @bot.hybrid_command()
    @commands.max_concurrency(2)
    @commands.check(lambda ctx: reason != 'check' or ctx.author.id != 3)
    async def work(ctx):
        await bot.work(ctx)

    @work.before_invoke
    async def before(ctx):
        if reason == 'before_invoke' and ctx.author.id == 3:
            raise commands.CommandError

    async with discord_with(bot) as (app,):
        # Text and slash commands share the two slots
        app.message('!work', 1)
        await app.replied('start 1')
        if reason == 'limit':
            app.slash('work', 2)
            await app.replied('start 2')
        app.slash('work', 3)
        await app.replied(f'{error} 3')
        if reason != 'limit':
            app.slash('work', 2)
            await app.replied('start 2')
        app.slash('work', 4)
        await app.replied('MaxConcurrencyReached 4')
        app.message('!work', 5)
        await app.replied('MaxConcurrencyReached 5')
        await app.finish(1)
        await app.finish(2)


@pytest.mark.parametrize('cls', [commands.Command, commands.Group])
@pytest.mark.asyncio
async def test_failed_prepare_override_gives_the_slot_back(cls):
    # Slash commands always gave it back
    class Late(cls):
        async def prepare(self, ctx):
            await super().prepare(ctx)
            if ctx.author.id == 1:
                raise commands.CommandError

    bot = Bot()

    @bot.command(cls=Late)
    @commands.max_concurrency(1)
    async def work(ctx):
        await bot.work(ctx)

    async with discord_with(bot) as (app,):
        app.message('!work', 1)
        await app.replied('CommandError 1')
        app.message('!work', 2)
        await app.replied('start 2')
        await app.finish(2)


@pytest.mark.parametrize('kind, per', [('text', 'role'), ('text', 'category'), ('slash', 'category')])
@pytest.mark.asyncio
async def test_slot_is_given_back_under_the_key_it_was_taken_with(kind, per):
    # A slash command has the roles that the member had when it was sent, so its key can only change with the category
    bot = Bot()

    @bot.hybrid_command()
    @commands.max_concurrency(1, getattr(BucketType, per))
    async def work(ctx):
        await bot.work(ctx)

    async with discord_with(bot) as (app,):

        def invoke(user):
            app.invoke(kind, 'work', user, channel={1: 0, 2: 1, 3: 2, 4: 2}[user])

        # First 1 and 2 have the same key, and 3 and 4 have another one
        for user, roles in ((1, [LOW_ROLE, HIGH_ROLE]), (2, [HIGH_ROLE]), (3, [LOW_ROLE]), (4, [LOW_ROLE])):
            app.change_roles(user, roles)
        for user in (1, 3):
            invoke(user)
            await app.replied(f'start {user}')
        # Then 1 has the key of 3 and 4
        app.change_roles(1, [LOW_ROLE])
        app.move_channel(0, CATEGORY_B)
        await app.settled()
        await app.finish(1)
        invoke(4)
        await app.replied('MaxConcurrencyReached 4')
        invoke(2)
        await app.replied('start 2')
        await app.finish(2)
        await app.finish(3)


# Both


@pytest.mark.parametrize('limiter', ['max_concurrency', 'cooldown'])
@text_and_slash
@pytest.mark.asyncio
async def test_update_keeps_the_limits(kind, limiter):
    bot = Bot()
    limit = commands.max_concurrency(1) if limiter == 'max_concurrency' else commands.cooldown(1, 60)

    @limit
    @bot.hybrid_command()
    async def work(ctx):
        await bot.work(ctx)

    @bot.command()
    async def describe(ctx):
        work.update(help='new')
        await say(ctx, work.help)

    async with discord_with(bot) as (app,):
        app.invoke(kind, 'work', 1)
        await app.replied('start 1')
        app.message('!describe', 9)
        await app.replied('new 9')
        app.invoke(kind, 'work', 2)
        await app.replied('MaxConcurrencyReached 2' if limiter == 'max_concurrency' else 'CommandOnCooldown 2')
        await app.finish(1)


class Tools(commands.Cog):
    @commands.hybrid_command()
    @commands.max_concurrency(1)
    async def slot(self, ctx):
        await ctx.bot.work(ctx)

    @commands.hybrid_command()
    @commands.cooldown(1, 60)
    async def cooldown(self, ctx):
        await say(ctx, 'start')

    @app_commands.command(description='...')
    @app_commands.checks.cooldown(1, 60)
    async def app_cooldown(self, interaction):
        await say(interaction, 'start')


@pytest.mark.parametrize(
    'kind, name, error',
    [
        ('text', 'slot', 'MaxConcurrencyReached'),
        ('slash', 'slot', 'MaxConcurrencyReached'),
        ('text', 'cooldown', 'CommandOnCooldown'),
        ('slash', 'cooldown', 'CommandOnCooldown'),
        ('slash', 'app_cooldown', 'CommandOnCooldown'),
    ],
)
@pytest.mark.asyncio
async def test_two_bots_with_the_same_cog_do_not_limit_each_other(kind, name, error):
    bots = Bot(), Bot()
    for bot in bots:
        await bot.add_cog(Tools())
    async with discord_with(*bots) as apps:
        for app in apps:
            app.invoke(kind, name, 1)
            await app.replied('start 1')
            app.invoke(kind, name, 1)
            await app.replied(f'{error} 1')
        if name == 'slot':
            for app in apps:
                await app.finish(1)


# Cooldowns


cooldown_kinds = pytest.mark.parametrize('kind', ['text', 'slash', 'app'])


@cooldown_kinds
@pytest.mark.asyncio
async def test_old_message_that_is_handled_late_does_not_end_the_cooldown(kind):
    bot = Bot()
    late = asyncio.Event()

    async def check(source):
        if sent(source) == 0:
            await defer(source)
            await late.wait()
        return True

    add_cooldown(bot, kind, check)
    async with discord_with(bot) as (app,):
        app.invoke(kind, 'work', 1, at=0)
        await app.settled()
        app.invoke(kind, 'work', 1, at=50)
        await app.replied('done 1')
        late.set()
        await app.replied('CommandOnCooldown 1')
        app.invoke(kind, 'work', 1, at=61)
        await app.replied('CommandOnCooldown 1')


@pytest.mark.parametrize(
    'query, answer', [('is_on_cooldown', True), ('get_cooldown_retry_after', 1.0), ('reset_cooldown', None)]
)
@text_and_slash
@pytest.mark.asyncio
async def test_asking_for_the_cooldown_does_not_end_it(kind, query, answer):
    bot = Bot()
    add_cooldown(bot, kind)

    @bot.hybrid_command()
    async def ask(ctx):
        await say(ctx, getattr(bot.get_command('work'), query)(ctx))

    async with discord_with(bot, ahead=2) as (app,):
        app.invoke(kind, 'work', 1, at=0)
        await app.replied('done 1')
        # Resetting the cooldown of user 2 does not reset the one of user 1
        user = 2 if query == 'reset_cooldown' else 1
        app.invoke(kind, 'ask', user, at=59)
        await app.replied(f'{answer} {user}')
        app.invoke(kind, 'work', 1, at=59)
        await app.replied('CommandOnCooldown 1')


@cooldown_kinds
@pytest.mark.asyncio
async def test_cooldown_ends_after_exactly_its_length(kind):
    bot = Bot()
    add_cooldown(bot, kind)
    async with discord_with(bot) as (app,):
        for at, reply in ((0, 'done'), (59, None), (60, 'done'), (60, None), (61, None), (120, 'done')):
            app.invoke(kind, 'work', 1, at=at)
            await app.replied(f'{reply or "CommandOnCooldown"} 1')


@text_and_slash
@pytest.mark.asyncio
async def test_cooldown_for_everybody_ends_after_exactly_its_length(kind):
    """Its Cooldown is always the same one, while the others get a new one when theirs has expired."""
    bot = Bot()

    @bot.hybrid_command()
    @commands.cooldown(1, 60)
    async def work(ctx):
        await say(ctx, 'done')

    async with discord_with(bot) as (app,):
        for user, at, reply in ((1, 0, 'done'), (2, 59, None), (2, 60, 'done'), (1, 60, None), (1, 120, 'done')):
            app.invoke(kind, 'work', user, at=at)
            await app.replied(f'{reply or "CommandOnCooldown"} {user}')


@pytest.mark.asyncio
async def test_dynamic_cooldown_that_expired_while_waiting_is_not_used():
    """The use of second 0 gets a cooldown of 1 second, and later ones get 60 seconds."""
    bot = Bot()
    first, second = asyncio.Event(), asyncio.Event()

    async def key(interaction):
        if sent(interaction) == 10:
            await defer(interaction)
            await second.wait()
        return interaction.user.id

    async def factory(interaction):
        if sent(interaction) == 0:
            await defer(interaction)
            await first.wait()
            return app_commands.Cooldown(1, 1)
        return app_commands.Cooldown(1, 60)

    @bot.tree.command(description='...')
    @app_commands.checks.dynamic_cooldown(factory, key=key)
    async def work(interaction):
        await say(interaction, 'done')

    async with discord_with(bot) as (app,):
        for at in (0, 10):
            app.slash('work', 1, at=at)
            await app.settled()
        for event in (first, second):
            event.set()
            await app.replied('done 1')
        app.slash('work', 1, at=12)
        await app.replied('CommandOnCooldown 1')


@pytest.mark.asyncio
async def test_simultaneous_uses_share_a_dynamic_cooldown():
    bot = Bot()
    ready = asyncio.Event()

    async def factory(interaction):
        await ready.wait()
        return app_commands.Cooldown(1, 60)

    @bot.tree.command(description='...')
    @app_commands.checks.dynamic_cooldown(factory)
    async def work(interaction):
        await say(interaction, 'done')

    async with discord_with(bot) as (app,):
        for _ in range(3):
            app.slash('work', 1)
        await app.settled()
        ready.set()
        await app.replied('done 1', 'CommandOnCooldown 1', 'CommandOnCooldown 1')


@text_and_slash
@pytest.mark.parametrize(
    'fails, error, steps',
    [
        ('nothing', None, ['before', 'callback', 'after']),
        ('callback', ValueError, ['before', 'callback', 'after', 'error handler']),
        ('callback', commands.BadArgument, ['before', 'callback', 'after', 'error handler']),
        ('callback', asyncio.CancelledError, ['before', 'callback', 'after']),
        ('after', commands.BadArgument, ['before', 'callback', 'after', 'error handler']),
        ('before', commands.BadArgument, ['before', 'error handler']),
    ],
)
@pytest.mark.asyncio
async def test_hooks_of_a_command_that_fails(kind, fails, error, steps):
    """Both kinds run the after hook whenever the callback has started, before the error handler and without the slot."""
    bot = Bot()
    seen, marked = [], []

    def step(name, ctx):
        seen.append((name, ctx.command_failed, bool(work._max_concurrency._mapping)))  # the last one is whether it has a slot
        if name == fails:
            raise error

    @bot.hybrid_command()
    @commands.max_concurrency(1, BucketType.default)
    async def work(ctx):
        await ctx.send('start')
        step('callback', ctx)

    @work.before_invoke
    async def before(ctx):
        step('before', ctx)

    @work.after_invoke
    async def after(ctx):
        marked.append(ctx.interaction and ctx.interaction.command_failed)
        step('after', ctx)

    @work.error
    async def on_error(ctx, error):
        step('error handler', ctx)

    async with discord_with(bot) as (discord,):
        discord.invoke(kind, 'work', 1)
        answers = ['start'] if 'callback' in steps else []
        if steps[-1] == 'error handler':
            wrapper = 'CommandInvokeError' if kind == 'text' else 'HybridCommandError'
            answers.append(f'{wrapper if error is ValueError else error.__name__} 1')
        await discord.replied(*answers)
        await discord.settled()
    states = {
        'before': (False, True),
        'callback': (False, True),
        'after': (fails == 'callback', False),
        'error handler': (True, False),
    }
    assert seen == [(name, *states[name]) for name in steps]
    assert marked == [None if kind == 'text' else fails == 'callback'] * steps.count('after')
