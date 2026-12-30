"""Views and modals of a bot that is connected to a fake Discord on 127.0.0.1."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time

import discord
from discord.ext import commands
import pytest

from fake_discord import CHANNEL, FakeDiscord, json_response, slash_data
from fake_views import Form, stored


class Gate:
    """Holds the answer to one edit. Discord has carried the edit out when `reached` is set."""

    def __init__(self):
        self.reached = asyncio.Event()
        self.opened = asyncio.Event()


class Discord(FakeDiscord):
    """With messages that keep their components and can be edited, and with modals."""

    def __init__(self):
        super().__init__()
        self.messages = {}  # ID -> the message, as users see it
        self.gates = []  # one for each of the next edits

    # What the bot asks for

    def _show(self, token, payload, message_id=None):
        if message_id is None:
            message = {**self._reply(token, payload.get('content') or ''), 'components': []}
            message_id = message['id']
            self.messages[message_id] = message
        self.messages[message_id].update({k: v for k, v in payload.items() if k in ('content', 'components')})
        return json.loads(json.dumps(self.messages[message_id]))

    async def _edit(self, token, message_id, payload):
        message = self._show(token, payload, message_id)
        if self.gates:
            gate = self.gates.pop(0)
            gate.reached.set()
            await gate.opened.wait()
        else:
            await self.update(message)  # the gateway is faster than the answer
        return message

    async def _message(self, request):
        return json_response(self._show(self._token(request), await request.json()))

    async def _callback(self, request):
        payload = await request.json()
        interaction = request.match_info['interaction']
        token = self._tokens[interaction]
        body = {'interaction': {'id': interaction, 'type': 3}}
        if payload['type'] != 9:  # not a modal
            if payload['type'] == 4:
                message = self._show(token, payload['data'])
            else:
                message = await self._edit(token, request.match_info['token'], payload['data'])
            body['interaction']['response_message_id'] = message['id']
            body['resource'] = {'type': payload['type'], 'message': message}
        return json_response(body)

    async def _other(self, request):
        path = request.path.split('/')
        if request.method == 'PATCH' and path[2] == 'channels':
            return json_response(await self._edit(self._token(request), path[-1], await request.json()))
        return await super()._other(request)

    # What users do

    async def update(self, message):
        await self._send('bot', 'MESSAGE_UPDATE', message)

    async def click(self, message_id, custom_id, author=1):
        """The interaction token is the ID of the message, so that an edit knows what to change."""
        message = self.messages[str(message_id)]
        assert custom_id in json.dumps(message['components'])
        data = {'custom_id': custom_id, 'component_type': 2}
        await self._interact(3, data, author, token=str(message_id), message=message)

    async def submit(self, custom_id, author=1):
        await self._interact(5, {'custom_id': custom_id, 'components': []}, author)

    async def _interact(self, type, data, author, **extra):
        payload = {**slash_data('', author, at=time.time()), 'type': type, 'data': data, **extra}
        await self._send('bot', 'INTERACTION_CREATE', payload)


class Menu(discord.ui.View):
    def __init__(self, name, **kwargs):
        super().__init__(**kwargs)
        self.name = name
        self.clicks = 0
        self.over = asyncio.Event()
        self.sent_forms = 0

    @discord.ui.button(label='0', custom_id='count')
    async def count(self, interaction, button):
        self.clicks += 1
        button.label = str(self.clicks)
        await interaction.response.edit_message(content=f'{self.name} {self.clicks}', view=self)

    @discord.ui.button(label='form', custom_id='open')
    async def open(self, interaction, button):
        await interaction.response.send_modal(FORM)
        self.sent_forms += 1
        await FORM.wait()
        await interaction.channel.send(f'{interaction.user.id} waited')

    async def on_timeout(self):
        self.over.set()


class Feedback(Form):
    async def on_submit(self, interaction):
        await super().on_submit(interaction)
        await interaction.response.send_message(f'thanks, {interaction.user.id}')


FORM = Feedback()  # no event loop runs here


@contextlib.asynccontextmanager
async def connect(monkeypatch):
    intents = discord.Intents.default()
    intents.message_content = True
    bot = commands.Bot('!', intents=intents, chunk_guilds_at_startup=False, guild_ready_timeout=0)

    @bot.command()
    async def ping(ctx):
        await ctx.send('pong')

    async with Discord.run(monkeypatch) as server, server.connected(bot) as user:

        async def handled():
            """Everything that the gateway sent before has been handled when the bot answers this."""
            user.replies.clear()
            await user.message('!ping', 1)
            await user.replied('pong')

        user.server, user.handled = server, handled
        yield bot, user


@pytest.mark.asyncio
async def test_life_of_a_menu(monkeypatch):
    async with connect(monkeypatch) as (bot, user):
        server = user.server
        channel = bot.get_channel(CHANNEL)

        # Sent, clicked
        menu = Menu('first', timeout=60)
        message = await channel.send('menu', view=menu)
        await server.click(message.id, 'count')
        await server._until(lambda: server.messages[str(message.id)]['content'] == 'first 1')
        await user.handled()

        # A click arrives while the bot edits the message, and its handler edits the message as well. The answer
        # and the update of the first edit arrive while the second one is on its way.
        first, second = Gate(), Gate()
        server.gates = [first, second]
        menu.count.label = 'edited'
        edit = asyncio.create_task(message.edit(view=menu))
        await first.reached.wait()
        shown = json.loads(json.dumps(server.messages[str(message.id)]))
        await server.click(message.id, 'count')
        await second.reached.wait()
        first.opened.set()
        await edit
        await server.update(shown)
        await user.handled()
        assert menu.count.label == '2'
        second.opened.set()
        await server._until(lambda: bot._connection._view_store.is_message_tracked(message.id))
        assert server.messages[str(message.id)]['content'] == 'first 2'

        # Another program disables a button
        shown = server.messages[str(message.id)]
        shown['components'][0]['components'][1]['disabled'] = True
        await server.update(shown)
        await user.handled()
        assert menu.open.disabled

        # A new menu takes its place, and then the old one times out
        new = Menu('second', timeout=60)
        await message.edit(view=new)
        menu.timeout = 0.05
        await asyncio.wait_for(menu.over.wait(), 10)
        assert await menu.wait() is True
        await server.click(message.id, 'count')
        await server._until(lambda: server.messages[str(message.id)]['content'] == 'second 1')
        assert (menu.clicks, new.clicks) == (2, 1)
        await user.handled()

        # Nobody answers after the end of the new one
        new.timeout = 0.05
        await asyncio.wait_for(new.over.wait(), 10)
        await server.click(message.id, 'count')
        await user.handled()
        assert new.clicks == 1
        await server._until(lambda: stored(bot) == {})


@pytest.mark.asyncio
async def test_form_that_is_opened_again_and_again(monkeypatch):
    async with connect(monkeypatch) as (bot, user):
        server = user.server
        FORM.submitted_by.clear()
        menu = Menu('menu', timeout=None)
        message = await bot.get_channel(CHANNEL).send('menu', view=menu)
        user.replies.clear()

        async def open_form(author):
            sent = menu.sent_forms
            user.replies.clear()
            await server.click(message.id, 'open', author)
            await server._until(lambda: menu.sent_forms > sent)

        for author in (1, 2, 1):
            await open_form(author)
            await server.submit('form', author)
            await server._until(lambda: len(user.replies) == 2)
            assert sorted(user.replies) == [f'{author} waited', f'thanks, {author}']
        assert FORM.submitted_by == [1, 2, 1]

        # Two users have it open. The first submission ends it, and the next send starts it again for both.
        await open_form(1)
        await open_form(2)
        await server.submit('form', 1)
        await server._until(lambda: len(user.replies) == 3)
        await open_form(3)
        await server.submit('form', 2)
        await server._until(lambda: len(user.replies) == 2)
        assert FORM.submitted_by == [1, 2, 1, 1, 2]
        menu.stop()
        assert stored(bot) == {}
