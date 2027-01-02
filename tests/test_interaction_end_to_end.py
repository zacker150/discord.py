"""Interactions of a bot that is connected to the fake Discord of tests/fakes over sockets on 127.0.0.1."""

from __future__ import annotations

import asyncio
import contextlib
import gc
import logging
import time

import discord
from discord import app_commands
from discord.ext import commands
import pytest

from fakes import payloads
from fakes.clock import until
from fakes.gateway import Gateway, Server
from fakes.http import Bucket, Fault, Limits, Rest, server
from fakes.interactions import Interactions

APP, GUILD, CHANNEL = 20, 10, 22
CALLBACK = ('POST', '/interactions/.*/callback')
MESSAGE_CONTENT = discord.Intents(message_content=True).value


@contextlib.contextmanager
def no_errors_in_background(expected):
    """An error that ends a task, or that the library or aiohttp catches, only gets into the log. Here it fails the test.

    `expected` are the types of those that belong to the test.
    """
    gc.collect()  # an earlier test that failed may have left some
    records = []
    handler = logging.Handler(logging.ERROR)
    handler.emit = records.append
    logging.getLogger().addHandler(handler)
    try:
        yield
        gc.collect()  # asyncio logs the error when the task is freed
    finally:
        logging.getLogger().removeHandler(handler)
    found = [record.exc_info and record.exc_info[0] for record in records]
    assert found == list(expected), [(record.getMessage(), record.exc_info) for record in records]


class Bot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__('!', intents=intents, chunk_guilds_at_startup=False, guild_ready_timeout=0)
        self.heard = []  # errors that got to the global handler
        self.tree.error(self.on_tree_error)

    async def on_command_error(self, ctx, error):
        self.heard.append(type(error))

    async def on_tree_error(self, interaction, error):
        self.heard.append(type(error))


async def end():
    """Wait for the commands that run, and then for their delete_after tasks."""
    for is_ours in (
        lambda task: task.get_name() == 'CommandTree-invoker',
        lambda task: task.get_coro().__name__ == 'inner_call',
    ):
        while tasks := [task for task in asyncio.all_tasks() if is_ours(task)]:
            await asyncio.wait(tasks)


class Discord:
    """HTTP, gateway and interactions of one bot, with one user in one channel."""

    def __init__(self, limits=None):
        me = payloads.member(APP, user=payloads.user(APP, bot=True))
        guild = payloads.guild(GUILD, channels=[payloads.channel(CHANNEL)], members=[me])
        self.gateway = Gateway(asyncio.get_running_loop().time, [guild], bot_id=APP, privileged=MESSAGE_CONTENT)
        self.sockets = Server(self.gateway)
        self.api = Interactions(APP)
        self.sockets.link(self.api.store)
        self.rest = Rest(gateways=[self.gateway], limits=limits)
        self.rest.mount(self.api, CALLBACK)
        self.rest.mount(self.api, ('*', f'/webhooks/{APP}/.*'), interaction=True)
        self.rest.mount(self.api, ('*', '/channels/.*'), auth=True)

    def slash(self, name, target=None):
        """The event of a slash command, or of a user menu that has a target."""
        data = dict(id='5', name=name, type=1)
        if target is not None:
            data.update(type=2, target_id=str(target), resolved=dict(users={str(target): payloads.user(target)}))
        return self.api.deliver(time.time, data=data, guild_id=GUILD, channel_id=CHANNEL)

    def interact(self, event):
        """Deliver an interaction, for the first time or again."""
        self.sockets.dispatch('INTERACTION_CREATE', event)

    def shown(self):
        """The bot's messages in the channel. A deferred response is not one yet."""
        found = [m for m in self.api.messages.values() if m['author']['id'] == str(APP) and not m['flags'] & 128]
        return ['(private) ' * bool(m['flags'] & 64) + m['content'] for m in found]

    async def shows(self, *texts):
        """Wait until the bot has sent as many messages as `texts`, and compare them."""
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(until(lambda: len(self.shown()) >= len(texts)), 10)
        assert self.shown() == list(texts)

    def requests(self):
        """What Discord got to see about interactions, and the status of its answer, even if that got lost."""
        found = []
        for method, path, _, _, _, status in self.api.requests:
            if not path.startswith('/channels'):
                name = 'callback' if path.endswith('/callback') else 'followup' if method == 'POST' else method.lower()
                found.append((name, status))
        return found


@contextlib.asynccontextmanager
async def connect(bot, *, raises=(), refused=0, limits=None):
    """`raises` are the types of the errors that end tasks of the bot. Discord refuses `refused` second responses."""
    w = Discord(limits)
    with no_errors_in_background(raises):
        async with w.sockets, server(w.rest), w.sockets.running(bot, login=False):
            await asyncio.wait_for(until(bot.is_ready), 10)
            w.rest.expect(*[400] * refused)
            yield w
            await end()
    w.api.assert_clean(*[40060] * refused)


@pytest.mark.parametrize('fault', ['drop', 'hang'])
@pytest.mark.asyncio
async def test_error_message_arrives_after_a_lost_defer(fault):
    bot = Bot()

    @bot.hybrid_command()
    async def work(ctx):
        await asyncio.wait_for(ctx.defer(), 0.5)

    @work.error
    async def work_error(ctx, error):
        await ctx.send('sorry')

    async with connect(bot, refused=1) as w:
        w.rest.plans.append(Fault(fault, after=True))
        w.interact(w.slash('work'))
        await w.shows('sorry')
        await end()
        assert w.requests() == [('callback', 200), ('callback', 400), ('followup', 200)]


@pytest.mark.asyncio
async def test_command_carries_on_if_the_library_defers_twice():
    bot = Bot()

    @bot.hybrid_command()
    async def work(ctx):
        await ctx.defer()
        await ctx.send('the answer')

    async with connect(bot, refused=1) as w:
        w.rest.plans.append(Fault(502, after=True))
        w.interact(w.slash('work'))
        await w.shows('the answer')
        await end()
        assert bot.heard == []
        assert w.requests() == [('callback', 200), ('callback', 400), ('followup', 200)]


@pytest.mark.parametrize('private', [False, True])
@pytest.mark.asyncio
async def test_helper_that_defers_while_the_command_answers(private):
    bot = Bot()

    @bot.hybrid_command()
    async def work(ctx):
        helper = asyncio.create_task(ctx.defer(ephemeral=private))
        await asyncio.sleep(0)
        try:
            await ctx.send('progress')
        except discord.HTTPException as error:
            assert private and error.code == 40060
        await helper
        await ctx.send('the answer')

    async with connect(bot, refused=1) as w:
        w.interact(w.slash('work'))
        # the private place of the defer is not used up
        await w.shows(*['(private) the answer'] if private else ['progress', 'the answer'])
        await end()
        assert bot.heard == []


@pytest.mark.asyncio
async def test_typing_blocks_of_two_tasks():
    bot = Bot()

    @bot.hybrid_command()
    async def work(ctx):
        async def part(name):
            async with ctx.typing():
                await ctx.send(name)

        await asyncio.gather(part('a'), part('b'))

    async with connect(bot, refused=1) as w:
        w.interact(w.slash('work'))
        await w.shows('a', 'b')
        await end()
        assert bot.heard == []


@pytest.mark.asyncio
async def test_two_answers_to_a_click():
    """The usual code for this: respond, or follow up after InteractionResponded."""
    bot = Bot()

    class Panel(discord.ui.View):
        @discord.ui.button(custom_id='button')
        async def button(self, interaction, button):
            async def note(text):
                try:
                    await interaction.response.send_message(text)
                except discord.InteractionResponded:
                    await interaction.followup.send(text, ephemeral=True)

            await asyncio.gather(interaction.response.edit_message(content='edited'), note('noted'))

    async with connect(bot, refused=1) as w:
        message = await bot.get_channel(CHANNEL).send('panel', view=Panel(timeout=None))
        w.interact(w.api.click(time.time, message.id, 'button', guild_id=GUILD, channel_id=CHANNEL))
        await w.shows('edited', '(private) noted')


@pytest.mark.asyncio
async def test_event_that_is_delivered_twice_is_answered_once():
    bot = Bot()

    @bot.hybrid_command()
    async def work(ctx):
        await ctx.send('the answer')

    @work.error
    async def work_error(ctx, error):
        await ctx.send('sorry')

    # the error handler can't answer either
    async with connect(bot, raises=[commands.CommandInvokeError], refused=2) as w:
        event = w.slash('work')
        w.interact(event)
        await w.shows('the answer')
        w.interact(event)
        await asyncio.wait_for(until(lambda: bot.heard), 10)
        await end()
        assert len(bot.heard) == 1
        assert w.shown() == ['the answer']


@pytest.mark.parametrize('kind', ['command', 'menu'])
@pytest.mark.asyncio
async def test_error_handler_that_raises_again_answers_once(kind):
    bot = Bot()

    if kind == 'menu':

        @bot.tree.context_menu(name='work')
        async def work(interaction, user: discord.User):
            raise ValueError

    else:

        @bot.tree.command()
        async def work(interaction):
            raise ValueError

    @work.error
    async def work_error(interaction, error):
        send = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
        await send('sorry')
        raise error

    raises = [app_commands.CommandInvokeError] if kind == 'command' else []
    async with connect(bot, raises=raises) as w:
        w.interact(w.slash('work', target=2 if kind == 'menu' else None))
        await w.shows('sorry')
        await end()
        assert w.shown() == ['sorry']
        assert bot.heard == [app_commands.CommandInvokeError]


@pytest.mark.parametrize('kind', ['command', 'hybrid', 'text'])
@pytest.mark.asyncio
async def test_global_error_handler_runs_if_the_commands_own_cannot_answer(kind):
    bot = Bot()

    async def work(ctx):
        raise ValueError

    async def work_error(ctx, error):
        raise RuntimeError('could not answer')

    raises = [RuntimeError if kind == 'command' else commands.CommandInvokeError]
    async with connect(bot, raises=raises) as w:
        if kind == 'command':

            @bot.tree.command(name='work')
            async def callback(interaction):
                raise ValueError

            callback.error(work_error)
            expected = app_commands.CommandInvokeError
        else:
            bot.hybrid_command(name='work')(work).error(work_error)
            expected = commands.HybridCommandError if kind == 'hybrid' else commands.CommandInvokeError

        if kind == 'text':
            w.api.store.write({'content': '!work'}, time.time(), str(CHANNEL), author=payloads.user(1))
        else:
            w.interact(w.slash('work'))
        await asyncio.wait_for(until(lambda: bot.heard), 10)
        assert bot.heard == [expected]


@pytest.mark.parametrize('fault', [None, 'drop', 'not json'])
@pytest.mark.asyncio
async def test_delete_after(fault):
    bot = Bot()

    @bot.hybrid_command()
    async def work(ctx):
        await ctx.send('bye', delete_after=0.2)

    async with connect(bot) as w:
        if fault is not None:
            kind = (200, {'Content-Type': 'application/json'}, b'{') if fault == 'not json' else fault
            w.rest.plans.extend(Fault(kind, only=('DELETE', '.*')) for _ in range(2))
        w.interact(w.slash('work'))
        await w.shows('bye')
        await end()
        assert [request for request in w.rest.requests if request.method == 'DELETE']
        assert w.shown() == (['bye'] if fault == 'not json' else [])  # the library deletes it again after a lost reply
        w.rest.plans.clear()  # aiohttp may send a deletion again by itself if the server hangs up


@pytest.mark.asyncio
async def test_timeout_during_the_rate_limit_keeps_the_answer():
    """The reply to the defer says that the next request has to wait. That must not hold up the defer itself."""
    bot = Bot()
    done = []

    @bot.hybrid_command()
    async def work(ctx):
        await asyncio.wait_for(ctx.defer(), 1)
        done.append(ctx.interaction.response.is_done())
        await ctx.send('the answer')

    limits = Limits()
    limits.bind(Bucket('callback', 1, 5, fixed=True), CALLBACK)
    limits.bind(Bucket('followup', 1, 5, fixed=True), ('POST', '/webhooks/.*'))
    async with connect(bot, limits=limits) as w:
        w.interact(w.slash('work'))
        await w.shows('the answer')
        assert done == [True]
