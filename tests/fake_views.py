"""Views and modals against a Discord in memory, without a network and without waiting.

FakeDiscord has a real `discord.Client`. Only the two functions that open a network connection are replaced:
`HTTPClient.request` and `AsyncWebhookAdapter.request`. Gateway events go in through the library's own parsers.
A test decides with a gate when the answer to a request arrives. The clock jumps to the next timer when nothing
else can run, so a timeout of an hour takes no time, and nothing depends on how fast the PC is.
"""

from __future__ import annotations

import asyncio
import functools
import inspect
import json
import threading
import types
from unittest import mock

import discord
from discord.webhook.async_ import async_context

CHANNEL = 10
APP = 20


class ClockLoop(asyncio.SelectorEventLoop):
    def __init__(self):
        super().__init__()
        self.now = 1000.0
        self.errors = []  # what asyncio would log
        self.set_exception_handler(lambda loop, context: self.errors.append(context))
        select = self._selector.select

        def jump(timeout=None):
            if timeout is None:
                raise RuntimeError('deadlock: nothing is scheduled')
            if timeout > 0:
                self.now += timeout + 1e-5  # real timers also fire slightly late
            return select(0)

        self._selector.select = jump

    def time(self):
        return self.now


def on_fake_clock(function):
    """Runs an async test in a ClockLoop, with a new FakeDiscord as its argument `d`."""

    @functools.wraps(function)
    def test(**kwargs):
        async def run():
            adapter = async_context.get()
            Counter.clicks.clear()
            d = FakeDiscord()
            await d.client._async_setup_hook()  # Client.start does this, too
            with mock.patch.object(adapter, 'request', d.webhook_request):
                await function(d, **kwargs)

        loop = ClockLoop()
        try:
            with mock.patch.object(discord.ui.view, 'time', types.SimpleNamespace(monotonic=loop.time)):
                loop.run_until_complete(run())
                assert loop.errors == []
        finally:
            for task in asyncio.all_tasks(loop):
                task.cancel()
            loop.run_until_complete(settle())
            loop.close()

    # pytest must not take `d` for a fixture
    signature = inspect.signature(function)
    test.__signature__ = signature.replace(parameters=[p for n, p in signature.parameters.items() if n != 'd'])
    return test


async def settle():
    """Runs everything that is ready, without moving the clock."""
    for _ in range(20):
        await asyncio.sleep(0)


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


def user(id):
    return {'id': str(id), 'username': f'user{id}', 'discriminator': '0', 'avatar': None, 'global_name': None}


def copy(payload):
    return json.loads(json.dumps(payload))


class FakeDiscord:
    def __init__(self):
        self.client = discord.Client(intents=discord.Intents.none())
        self.state = self.client._connection
        self.store = self.state._view_store
        self.client.http.request = self.http_request
        self.messages = {}  # id -> message payload, as Discord stores it
        self.next_id = 1000
        self.fail = None  # Raised by the next request instead of answering it.
        self.gate = None  # A future: the request is applied, but answered only when this is done.
        dm = {'id': str(CHANNEL), 'type': 1, 'recipients': [user(1)], 'last_message_id': None}
        self.state.user = discord.ClientUser(state=self.state, data=user(APP))
        self.channel = self.state.add_dm_channel(dm)

    # The network.

    async def http_request(self, route, *, files=None, form=None, json=None, **_):
        if route.method == 'POST' and route.path == '/channels/{channel_id}/messages':
            return await self.answer(None, json)
        if route.method == 'PATCH' and route.path == '/channels/{channel_id}/messages/{message_id}':
            return await self.answer(int(route.url.rsplit('/', 1)[1]), json)
        raise NotImplementedError(route)

    async def webhook_request(self, route, session, *, payload=None, multipart=None, params=None, **_):
        if route.path.endswith('/callback'):
            interaction = {'id': '1', 'type': 3}
            if payload['type'] in (5, 6, 9):  # A deferred reply or edit and a modal have no new message yet.
                await self.answer_gate()
                return {'interaction': interaction}
            target = self.responding_to if payload['type'] == 7 else None
            message = await self.answer(target, payload['data'])
            interaction['response_message_id'] = message['id']
            return {'interaction': interaction, 'resource': {'type': payload['type'], 'message': message}}
        if route.method == 'PATCH':
            return await self.answer(self.responding_to, payload)
        raise NotImplementedError(route)

    async def answer_gate(self):
        if self.fail:
            error, self.fail = self.fail, None
            raise error
        gate, self.gate = self.gate, None
        await asyncio.sleep(0)
        if gate:
            await gate

    async def answer(self, message_id, payload):
        if self.fail:
            error, self.fail = self.fail, None
            raise error
        if message_id is None:
            self.next_id += 1
            message_id = self.next_id
        message = self.messages.setdefault(message_id, self.new_message(message_id))
        if 'components' in payload:
            message['components'] = copy(payload['components'])
        answer = copy(message)
        await self.answer_gate()
        return answer

    def new_message(self, id):
        return {
            'id': str(id),
            'channel_id': str(CHANNEL),
            'author': user(APP),
            'content': '',
            'timestamp': '2026-01-01T00:00:00+00:00',
            'edited_timestamp': None,
            'tts': False,
            'mention_everyone': False,
            'mentions': [],
            'mention_roles': [],
            'attachments': [],
            'embeds': [],
            'pinned': False,
            'type': 0,
            'components': [],
        }

    # What users and the gateway do.

    def interaction(self, type, data, message_id=None, user_id=1):
        self.next_id += 1
        payload = {
            'id': str(self.next_id),
            'application_id': str(APP),
            'type': type,
            'token': 't',
            'version': 1,
            'channel_id': str(CHANNEL),
            'channel': {'id': str(CHANNEL), 'type': 1},
            'user': user(user_id),
            'data': data,
            'attachment_size_limit': 1,
            'entitlements': [],
            'authorizing_integration_owners': {},
            'context': 1,
        }
        if message_id is not None:
            payload['message'] = copy(self.messages[message_id])
        return payload

    def as_object(self, payload):
        """The library's own object for an interaction, to respond to by hand."""
        self.responding_to = int(payload['message']['id']) if 'message' in payload else None
        interaction = discord.Interaction(data=payload, state=self.state)
        return interaction

    def click(self, message_id, custom_id, user_id=1):
        assert custom_id in json.dumps(self.messages[message_id]['components']), 'the button is not on the message'
        data = {'custom_id': custom_id, 'component_type': 2}
        self.state.parse_interaction_create(self.interaction(3, data, message_id, user_id))

    def submit(self, custom_id, user_id=1):
        data = {'custom_id': custom_id, 'components': []}
        self.state.parse_interaction_create(self.interaction(5, data, user_id=user_id))

    def message_update(self, message, **extra):
        self.state.parse_message_update({**copy(message), **extra})

    def disable(self, message_id, **extra):
        """Another program disables the first button, and Discord tells the bot."""
        message = self.messages[message_id]
        message['components'][0]['components'][0]['disabled'] = True
        self.message_update(message, **extra)

    def message_from_before_a_restart(self, custom_id):
        """Its button is on the screen, but no view of this process was sent with it."""
        self.next_id += 1
        button = {'type': 2, 'style': 2, 'label': 'old', 'custom_id': custom_id}
        self.messages[self.next_id] = self.new_message(self.next_id)
        self.messages[self.next_id]['components'] = [{'type': 1, 'components': [button]}]
        return self.next_id

    async def held(self, request):
        """Starts a request that Discord carries out, but whose answer is on its way until the gate is opened."""
        self.gate = gate = asyncio.get_running_loop().create_future()
        task = asyncio.create_task(request)
        await settle()
        return task, gate

    def command(self, user_id=1):
        """A slash command of a user, to respond to by hand."""
        return self.as_object(self.interaction(2, {'id': '5', 'name': 'x', 'type': 1}, user_id=user_id))

    def clicked(self, message_id, custom_id='ok', user_id=1):
        """A click that no view gets, to respond to by hand."""
        data = {'custom_id': custom_id, 'component_type': 2}
        return self.as_object(self.interaction(3, data, message_id, user_id=user_id))

    def anything_stored(self):
        return stored(self.client)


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

    def __init__(self, **kwargs):
        super().__init__(custom_id='form', **kwargs)
        self.submitted_by = []
        self.timeouts = 0

    async def on_submit(self, interaction):
        self.submitted_by.append(interaction.user.id)

    async def on_timeout(self):
        self.timeouts += 1
