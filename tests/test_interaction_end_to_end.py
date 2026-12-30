"""Interactions of a bot that is connected to a fake Discord on 127.0.0.1."""

from __future__ import annotations

import asyncio
import contextlib
import time

import discord
from discord import app_commands
from discord.ext import commands
import pytest

from fake_discord import CHANNEL, FakeDiscord, channel_data, json_response, member_data, message_data, slash_data
from fake_interactions import no_errors_in_background


class Discord(FakeDiscord):
    """With the rules for interactions: one initial response, then follow-ups.

    A reply is recorded as its text. One that only the user can see is recorded as '(private) text'.
    """

    def __init__(self):
        super().__init__()
        self.faults = []  # one for each request about an interaction: ok, 502, disconnect or hang. All of them do the work
        self.requests = []  # what was requested, and the status
        self.pending = {}  # interaction ID -> flags of an accepted defer, until the first follow-up
        self.accepted = {}  # interaction ID -> type of the initial response

    async def _send(self, token, event, data):
        if event == 'INTERACTION_CREATE':
            data['token'] = data['id']
        await super()._send(token, event, data)

    async def interact(self, data):
        """Deliver an interaction. It is a new one unless this data was delivered before."""
        await self._send('bot', 'INTERACTION_CREATE', data)

    async def _callback(self, request):
        payload = await request.json()
        interaction = request.match_info['interaction']
        if interaction in self.accepted:
            return await self._answer(request, 'callback', 400, {'code': 40060, 'message': 'Already acknowledged.'})
        kind = self.accepted[interaction] = payload['type']
        data = payload.get('data') or {}
        body = {'interaction': {'id': interaction, 'type': 2}}
        if kind == 5:
            self.pending[interaction] = data.get('flags', 0)
        elif kind in (4, 7):
            body['resource'] = {'type': kind, 'message': self._show(interaction, data)}
        return await self._answer(request, 'callback', 200, body)

    async def _other(self, request):
        path = request.path.split('/')
        if path[:3] != ['', 'api', 'webhooks']:
            return await super()._other(request)
        interaction = path[4]
        if request.method == 'DELETE':
            self.replies[self._tokens[interaction]].append('deleted')
            return await self._answer(request, 'delete', 204, None)
        assert request.method == 'POST'
        if interaction not in self.accepted:
            return await self._answer(request, 'followup', 404, {'code': 10015, 'message': 'Unknown Webhook'})
        data = await request.json()
        data['flags'] = self.pending.pop(interaction, data.get('flags', 0))
        return await self._answer(request, 'followup', 200, self._show(interaction, data))

    def _show(self, interaction, data):
        private = '(private) ' if data.get('flags', 0) & 64 else ''
        return {**self._reply(self._tokens[interaction], private + data['content']), 'flags': data.get('flags', 0)}

    async def _answer(self, request, what, status, body):
        fault = self.faults.pop(0) if self.faults else 'ok'
        self.requests.append((what, status))
        if fault == 'disconnect':
            request.transport.close()
        elif fault == 'hang':
            while request.transport is not None:
                await asyncio.sleep(0.005)
        elif fault == '502':
            return json_response({}, 502)
        return json_response(body, status)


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


@contextlib.asynccontextmanager
async def connect(monkeypatch, bot, raises=()):
    """`raises` are the types of the errors that end tasks of the bot."""
    with no_errors_in_background(raises):
        async with Discord.run(monkeypatch) as server, server.connected(bot) as user:
            user.server = server
            yield user
            await end()


def slash(name, author=1, **kwargs):
    return slash_data(name, author, at=time.time(), **kwargs)  # older ones have expired


def click(custom_id, author=1):
    """A click on a button of a message."""
    message = {**message_data('panel', 999), 'channel_id': str(CHANNEL)}
    return {
        **slash('', author),
        'type': 3,
        'data': {'custom_id': custom_id, 'component_type': 2},
        'channel': {**channel_data(), 'permissions': '0'},
        'member': {**member_data(author), 'permissions': '0'},
        'message': message,
    }


@pytest.mark.parametrize('fault', ['disconnect', 'hang'])
@pytest.mark.asyncio
async def test_error_message_arrives_after_a_lost_defer(monkeypatch, fault):
    bot = Bot()

    @bot.hybrid_command()
    async def work(ctx):
        await asyncio.wait_for(ctx.defer(), 0.5)

    @work.error
    async def work_error(ctx, error):
        await ctx.send('sorry')

    async with connect(monkeypatch, bot) as user:
        user.server.faults = [fault]
        await user.server.interact(slash('work'))
        await user.replied('sorry')
        await end()
        assert user.server.requests == [('callback', 200), ('callback', 400), ('followup', 200)]


@pytest.mark.asyncio
async def test_command_carries_on_if_the_library_defers_twice(monkeypatch):
    bot = Bot()

    @bot.hybrid_command()
    async def work(ctx):
        await ctx.defer()
        await ctx.send('the answer')

    async with connect(monkeypatch, bot) as user:
        user.server.faults = ['502']
        await user.server.interact(slash('work'))
        await user.replied('the answer')
        await end()
        assert bot.heard == []
        assert user.server.requests == [('callback', 200), ('callback', 400), ('followup', 200)]


@pytest.mark.parametrize('private', [False, True])
@pytest.mark.asyncio
async def test_helper_that_defers_while_the_command_answers(monkeypatch, private):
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

    async with connect(monkeypatch, bot) as user:
        await user.server.interact(slash('work'))
        if private:  # the private place of the defer is not used up
            await user.replied('(private) the answer')
        else:
            await user.replied('progress', 'the answer')
        await end()
        assert bot.heard == []


@pytest.mark.asyncio
async def test_typing_blocks_of_two_tasks(monkeypatch):
    bot = Bot()

    @bot.hybrid_command()
    async def work(ctx):
        async def part(name):
            async with ctx.typing():
                await ctx.send(name)

        await asyncio.gather(part('a'), part('b'))

    async with connect(monkeypatch, bot) as user:
        await user.server.interact(slash('work'))
        await user.replied('a', 'b')
        await end()
        assert bot.heard == []


@pytest.mark.asyncio
async def test_two_answers_to_a_click(monkeypatch):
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

    async with connect(monkeypatch, bot) as user:
        bot.add_view(Panel(timeout=None))
        await user.server.interact(click('button'))
        await user.replied('edited', '(private) noted')


@pytest.mark.asyncio
async def test_event_that_is_delivered_twice_is_answered_once(monkeypatch):
    bot = Bot()

    @bot.hybrid_command()
    async def work(ctx):
        await ctx.send('the answer')

    @work.error
    async def work_error(ctx, error):
        await ctx.send('sorry')

    # the error handler can't answer either
    async with connect(monkeypatch, bot, raises=[commands.CommandInvokeError]) as user:
        data = slash('work')
        await user.server.interact(data)
        await user.replied('the answer')
        await user.server.interact(data)
        await user.server._until(lambda: len(bot.heard) == 1)
        await end()
        assert user.replies == []


@pytest.mark.parametrize('kind', ['command', 'menu'])
@pytest.mark.asyncio
async def test_error_handler_that_raises_again_answers_once(monkeypatch, kind):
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
    async with connect(monkeypatch, bot, raises) as user:
        await user.server.interact(slash('work', target=2 if kind == 'menu' else None))
        await user.replied('sorry')
        await end()
        assert user.replies == []
        assert bot.heard == [app_commands.CommandInvokeError]


@pytest.mark.parametrize('kind', ['command', 'hybrid', 'text'])
@pytest.mark.asyncio
async def test_global_error_handler_runs_if_the_commands_own_cannot_answer(monkeypatch, kind):
    bot = Bot()

    async def work(ctx):
        raise ValueError

    async def work_error(ctx, error):
        raise RuntimeError('could not answer')

    raises = [RuntimeError if kind == 'command' else commands.CommandInvokeError]
    async with connect(monkeypatch, bot, raises) as user:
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
            await user.message('!work', 1)
        else:
            await user.server.interact(slash('work'))
        await user.server._until(lambda: bot.heard)
        assert bot.heard == [expected]


@pytest.mark.parametrize('fault', ['ok', 'disconnect'])
@pytest.mark.asyncio
async def test_delete_after(monkeypatch, fault):
    bot = Bot()

    @bot.hybrid_command()
    async def work(ctx):
        await ctx.send('bye', delete_after=0.2)

    async with connect(monkeypatch, bot) as user:
        user.server.faults = ['ok', fault, fault]
        await user.server.interact(slash('work'))
        await user.replied('bye')
        await end()
        # aiohttp may send a deletion again by itself
        assert user.replies in (['deleted'], ['deleted'] * 2)


@pytest.mark.asyncio
async def test_timeout_during_the_rate_limit_keeps_the_answer(monkeypatch):
    """The reply to the defer says that the next request has to wait. That must not hold up the defer itself."""
    bot = Bot()
    done = []

    @bot.hybrid_command()
    async def work(ctx):
        await asyncio.wait_for(ctx.defer(), 1)
        done.append(ctx.interaction.response.is_done())
        await ctx.send('the answer')

    answer = Discord._answer

    async def limited(self, *args):
        response = await answer(self, *args)
        response.headers.update({'X-Ratelimit-Remaining': '0', 'X-Ratelimit-Reset-After': '5'})
        return response

    monkeypatch.setattr(Discord, '_answer', limited)
    async with connect(monkeypatch, bot) as user:
        await user.server.interact(slash('work'))
        await user.replied('the answer')
        assert done == [True]
