"""A bot with views and modals, connected to the Discord of tests/fakes. Everything runs in memory and on virtual time.

World has the bot, its users, and other programs that change its messages. A test decides with a gate when the answer
to a request arrives, and it can keep the gateway from delivering updates of messages. The clock jumps to the next timer
when nothing else can run, so a timeout of an hour takes no time, and nothing depends on how fast the PC is.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import functools
import inspect
import threading
import time

import discord
from discord.webhook.async_ import AsyncWebhookAdapter, async_context

from fakes import payloads
from fakes.clock import run, settle, until
from fakes.gateway import Gateway, Server
from fakes.http import Fault, Rest, memory
from fakes.interactions import Interactions

APP, GUILD, CHANNEL = 20, 1, 10
COMMAND = {'id': '5', 'name': 'x', 'type': 1}


def on_fake_clock(function):
    """Runs an async test on virtual time, with a World whose bot is connected as its argument `d`.

    Virtual time never runs out while a bot is connected, so a test that waits for nothing ends after 1000 seconds of it.
    """

    async def with_a_world(**kwargs):
        Counter.clicks.clear()
        async with World().running() as d:
            await asyncio.wait_for(function(d, **kwargs), 1000)

    @functools.wraps(function)
    def test(**kwargs):
        run(with_a_world(**kwargs), patch_datetime=True)  # Discord and the library agree on the date

    # pytest must not take `d` for a fixture
    signature = inspect.signature(function)
    test.__signature__ = signature.replace(parameters=[p for n, p in signature.parameters.items() if n != 'd'])
    return test


def in_a_thread(function):
    """Runs `function` to its end in another thread. No event loop runs there, as in module-level code."""
    result = []
    thread = threading.Thread(target=lambda: result.append(function()), name='another thread')
    thread.start()
    thread.join()
    return result[0]


def stored(client):
    """The tables of the view store that aren't empty, apart from those that hold nothing of a view.

    `_sent_modals` has only weak references.
    """
    others = {'_state', '_ViewStore__tasks', '_registered_dynamic_items', '_sent_modals'}
    return {name: value for name, value in vars(client._connection._view_store).items() if name not in others and value}


class World:
    def __init__(self, client=None):
        intents = discord.Intents(guilds=True, guild_messages=True)
        self.client = client or discord.Client(intents=intents, guild_ready_timeout=0)
        self.state = self.client._connection
        self.api = Interactions(APP)
        self.messages = self.api.messages  # ID -> the message, as users see it
        bot = payloads.member(APP, user=payloads.user(APP, bot=True))
        guild = payloads.guild(GUILD, channels=[payloads.channel(CHANNEL)], members=[bot])
        self.gateway = Gateway(time.monotonic, [guild], bot_id=APP)
        self.server = Server(self.gateway)
        self.server.link(self.api.store)
        self.restarts = []
        self.rest = Rest(gateways=[self.gateway])
        self.rest.mount(self.api, ('POST', '/interactions/.*/callback'))
        self.rest.mount(self.api, ('*', f'/webhooks/{APP}/.*'), interaction=True)
        self.rest.mount(self.api, ('*', '/channels/.*'), auth=True)

    @contextlib.asynccontextmanager
    async def running(self):
        """Logs the bot in. The end checks that it did nothing that Discord forbids."""
        async_context.set(AsyncWebhookAdapter())  # no rate limits left from an earlier test, whose clock was another one
        with memory(self.rest):
            async with self.server.running(self.client, memory=True, login=False):
                await self.ready()
                yield self
            await asyncio.gather(*self.restarts)
        await self.server.cleanup()
        self.api.assert_clean()

    async def ready(self):
        await asyncio.wait_for(until(self.client.is_ready), 60)
        self.channel = self.client.get_channel(CHANNEL)

    async def restart(self):
        """Closes the client and starts it again, which needs Client.clear."""
        await self.client.close()
        self.client.clear()
        await self.client._async_setup_hook()  # Client.login doesn't do this again, so client.loop would be missing
        await asyncio.sleep(5)  # Discord allows one login in 5 seconds
        self.restarts.append(asyncio.create_task(self.client.start(self.gateway.token)))
        await self.ready()

    @contextlib.asynccontextmanager
    async def only_http(self):
        """Without the gateway. The client doesn't know its event loop, because that is what Client.login tells it."""
        with memory(self.rest):
            await self.client.http.static_login(self.gateway.token)
            self.channel = self.client.get_partial_messageable(CHANNEL)
            try:
                yield self
            finally:
                await self.client.http.close()
        self.api.assert_clean()

    @property
    def store(self):
        return self.state._view_store  # Client.clear makes a new one

    def anything_stored(self):
        return stored(self.client)

    # What the bot does

    async def send(self, view):
        return await self.channel.send('menu', view=view)

    async def held(self, request):
        """Starts a request that Discord carries out, but whose answer is on its way until the gate is opened.

        The bot has got the update of the message by then, unless updates are late.
        """
        gate = asyncio.Event()
        self.rest.plans.append(Fault(gate=gate))
        task = asyncio.create_task(request)
        await settle()
        assert not self.rest.plans, 'the bot has sent nothing'
        return task, gate

    # What users do

    async def interact(self, event):
        """Sends an interaction to the bot. Returns the library's own object for it, to respond to by hand."""
        received = self.client.wait_for('interaction', check=lambda i: i.token == event['token'], timeout=30)
        self.server.dispatch('INTERACTION_CREATE', event)
        interaction = await received
        await self.seen()
        return interaction

    async def command(self, user_id=1):
        return await self.interact(self.used_command(user_id))

    def used_command(self, user_id):
        return self.api.deliver(time.time, data=COMMAND, user_id=user_id, guild_id=GUILD, channel_id=CHANNEL)

    async def send_modal(self, modal, user_id=1):
        """A user runs a command that answers with this modal."""
        interaction = await self.command(user_id)
        await interaction.response.send_modal(modal)

    async def click(self, message_id, custom_id='ok', user_id=1):
        where = dict(guild_id=GUILD, channel_id=CHANNEL)
        return await self.interact(self.api.click(time.time, message_id, custom_id, user_id=user_id, **where))

    async def submit(self, user_id=1, *, text='text', form=None):
        """A user sends off the form that they opened last, or the one of form_from_before_a_restart."""
        if form is None:
            responses = reversed(list(self.api.responses.items()))
            form = next(t for t, r in responses if r.modal and r.event['member']['user']['id'] == str(user_id))
        await self.interact(self.api.submit(time.time, form, {'text': text}))

    # What other programs do, and the bot before a restart

    def edit(self, message_id, **changes):
        message = self.messages[str(message_id)]
        self.api.store.write(changes, time.time(), message['channel_id'], previous=message)

    async def disable(self, message_id, index=0):
        """Another program disables a button, and Discord tells the bot."""
        rows = copy.deepcopy(self.messages[str(message_id)]['components'])
        rows[0]['components'][index]['disabled'] = True
        self.edit(message_id, components=rows)
        await self.seen()

    def message_from_before_a_restart(self, custom_id):
        """Its button is on the screen, but no view of this process was sent with it."""
        button = {'type': 2, 'style': 2, 'label': 'old', 'custom_id': custom_id}
        data = {'content': 'menu', 'components': [{'type': 1, 'components': [button]}]}
        return self.api.store.write(data, time.time(), str(CHANNEL), author=self.api.user)['id']

    def form_from_before_a_restart(self, form, user_id=1):
        """The user has a form like this one open, but this process didn't send it."""
        event = self.used_command(user_id)
        path = f'/interactions/{event["id"]}/{event["token"]}/callback'
        status, _, error = self.api.handle('POST', path, {}, {'type': 9, 'data': form.to_dict()}, time.time)
        assert status == 204, error
        return event['token']

    def leave_out_message_ids(self):
        """Answers to responses don't say which message they made or changed. Discord calls that field optional."""
        self.api.callback_details = False

    async def webhook(self):
        """A webhook that the bot made in its channel. Its messages are in the same place as the bot's other ones."""
        self.rest.store, self.rest.messages, self.rest.ids = self.api.store, self.messages, self.api.ids
        self.rest.webhook(1, 'hook', channel=CHANNEL, application_id=str(APP))
        return await self.client.fetch_webhook(1)

    def name_the_interaction(self, message_id):
        """Updates of this reply have the deprecated field `interaction` from now on, as Discord documents it.

        tests/fakes leaves the field out.
        """
        message = self.messages[str(message_id)]
        source = message['interaction_metadata']
        message['interaction'] = {'id': source['id'], 'type': source['type'], 'name': 'x', 'user': source['user']}

    # When updates arrive

    @property
    def wire(self):
        return self.server.wires[-1]

    async def seen(self):
        """The bot has handled everything that was sent to it so far."""
        await self.wire.seen()
        await settle()  # Before Python 3.12, a bot in memory may still have to handle the last event

    async def delay_updates(self):
        """From now on, updates of messages are on their way until the test lets them arrive. Earlier ones have arrived."""
        await self.seen()
        self.wire.plan.hold.add('MESSAGE_UPDATE')

    async def update_arrives(self):
        """The oldest one that is on its way."""
        await self.wire.release()
        await self.seen()

    async def updates_arrive(self):
        """All that are on their way, and later ones without a delay."""
        self.wire.plan.hold.clear()
        while self.wire.held:
            await self.update_arrives()

    async def keeps_its_label(self, view, message_id, make_edit, label='new'):
        """Whether the button has its new label if the update of an earlier edit arrives while the label is on its way."""
        await self.delay_updates()
        self.edit(message_id, content='edited by another program')
        view.buttons['ok'].label = label
        edit, gate = await self.held(make_edit())
        assert len(self.wire.held) == 2, 'the updates of both edits'
        await self.update_arrives()
        kept = view.buttons['ok'].label == label
        gate.set()
        await edit
        await self.updates_arrive()
        return kept


class Clicks(discord.ui.View):
    """A view with one button per custom_id, which records its clicks."""

    def __init__(self, *custom_ids, timeout=None, dynamic=()):
        super().__init__(timeout=timeout)
        self.clicks = []
        self.timed_out = False
        self.buttons = {}
        for custom_id in custom_ids:
            button = discord.ui.Button(label=custom_id, custom_id=custom_id)
            button.callback = self.recorder(custom_id)
            self.buttons[custom_id] = button
            self.add_item(button)
        for item in dynamic:
            self.add_item(item)

    def recorder(self, custom_id):
        async def callback(interaction):
            self.clicks.append(custom_id)

        return callback

    async def on_timeout(self):
        self.timed_out = True


class Counter(discord.ui.DynamicItem[discord.ui.Button], template=r'counter:(?P<n>[0-9]+)'):
    clicks = []

    def __init__(self, n):
        super().__init__(discord.ui.Button(label=str(n), custom_id=f'counter:{n}'))

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match['n']))

    async def callback(self, interaction):
        self.clicks.append(self.custom_id)


class Form(discord.ui.Modal, title='Form'):
    """A modal that always has the same custom_id, which records who submitted it."""

    text = discord.ui.Label(text='Text', component=discord.ui.TextInput(custom_id='text'))

    def __init__(self, **kwargs):
        super().__init__(custom_id='form', **kwargs)
        self.submitted_by = []
        self.timeouts = 0

    async def on_submit(self, interaction):
        self.submitted_by.append(interaction.user.id)

    async def on_timeout(self):
        self.timeouts += 1
