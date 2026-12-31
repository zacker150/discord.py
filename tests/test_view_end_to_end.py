"""Views and modals of a bot that is logged in to the Discord of tests/fakes on 127.0.0.1.

The library's own websocket and HTTP code carries everything.
"""

from __future__ import annotations

import asyncio
import contextlib

import discord
from discord.ext import commands
import pytest

from fake_views import Form, World
from fakes.clock import until
from fakes.http import Fault, Limits, server


async def eventually(condition):
    await asyncio.wait_for(until(condition), 30)


class Online(World):
    """A World on a real event loop, with real sockets."""

    def __init__(self):
        intents = discord.Intents(guilds=True, guild_messages=True)
        super().__init__(commands.Bot('!', intents=intents, guild_ready_timeout=0))
        # The bot sleeps in real time until a rate limit is over, so the limits are over 100 times as fast
        self.rest.limits = Limits.measured(scale=0.01)

    @contextlib.asynccontextmanager
    async def running(self):
        async with self.server, server(self.rest), self.server.running(self.client, login=False):
            await self.ready()
            yield self
        self.api.assert_clean()

    def content(self, message):
        """What users see."""
        return self.messages[str(message.id)]['content']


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


@pytest.mark.asyncio
async def test_life_of_a_menu():
    async with Online().running() as d:
        # Sent, clicked
        menu = Menu('first', timeout=60)
        message = await d.send(menu)
        await d.click(message.id, 'count')
        await eventually(lambda: d.content(message) == 'first 1')
        await d.seen()

        # A click arrives while the bot edits the message, and its handler edits the message as well. The answer
        # and the update of the first edit arrive while the second one is on its way.
        await d.delay_updates()
        first, second = asyncio.Event(), asyncio.Event()
        d.rest.plans.extend([Fault(gate=first), Fault(gate=second)])
        menu.count.label = 'edited'
        edit = asyncio.create_task(message.edit(view=menu))
        await eventually(lambda: len(d.rest.plans) == 1)
        await d.click(message.id, 'count')
        await eventually(lambda: not d.rest.plans)
        first.set()
        await edit
        await d.update_arrives()
        assert menu.count.label == '2'
        second.set()
        await eventually(lambda: d.store.is_message_tracked(message.id))
        assert d.content(message) == 'first 2'
        await d.updates_arrive()

        # Another program disables a button
        await d.disable(message.id, 1)
        assert menu.open.disabled

        # A new menu takes its place, and then the old one times out
        new = Menu('second', timeout=60)
        await message.edit(view=new)
        menu.timeout = 0.05
        await asyncio.wait_for(menu.over.wait(), 30)
        assert await menu.wait() is True
        await d.click(message.id, 'count')
        await eventually(lambda: d.content(message) == 'second 1')
        assert (menu.clicks, new.clicks) == (2, 1)
        await d.seen()

        # Nobody answers after the end of the new one
        new.timeout = 0.05
        await asyncio.wait_for(new.over.wait(), 30)
        await d.click(message.id, 'count')
        assert new.clicks == 1
        await eventually(lambda: d.anything_stored() == {})


@pytest.mark.asyncio
async def test_form_that_is_opened_again_and_again():
    async with Online().running() as d:
        FORM.submitted_by.clear()
        menu = Menu('menu', timeout=None)
        message = await d.send(menu)

        def replies():
            """What the bot has said since the last form was opened."""
            return [m['content'] for m in list(d.messages.values())[said:]]

        async def open_form(user_id):
            sent = menu.sent_forms
            await d.click(message.id, 'open', user_id)
            await eventually(lambda: menu.sent_forms > sent)
            return len(d.messages)

        for user_id in (1, 2, 1):
            said = await open_form(user_id)
            await d.submit(user_id)
            await eventually(lambda: len(replies()) == 2)
            assert sorted(replies()) == [f'{user_id} waited', f'thanks, {user_id}']
        assert FORM.submitted_by == [1, 2, 1]

        # Two users have it open. The first submission ends it, and the next send starts it again for both.
        await open_form(1)
        said = await open_form(2)
        await d.submit(1)
        await eventually(lambda: len(replies()) == 3)
        said = await open_form(3)
        await d.submit(2)
        await eventually(lambda: len(replies()) == 2)
        assert FORM.submitted_by == [1, 2, 1, 1, 2]
        menu.stop()
        assert d.anything_stored() == {}
