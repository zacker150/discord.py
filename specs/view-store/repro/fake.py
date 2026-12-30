"""A real `discord.Client` whose HTTP requests are answered by a small in-memory Discord.

Only the two functions that open a network connection are replaced: `HTTPClient.request` and
`AsyncWebhookAdapter.request`. Gateway events go in through the library's own parsers.
"""

import asyncio
import contextlib
import json

import discord
from discord.webhook.async_ import async_context

CHANNEL = 10
APP = 20


def user(id):
    return {'id': str(id), 'username': f'user{id}', 'discriminator': '0', 'avatar': None, 'global_name': None}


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
            message['components'] = json.loads(json.dumps(payload['components']))
        answer = json.loads(json.dumps(message))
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
            payload['message'] = json.loads(json.dumps(self.messages[message_id]))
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
        self.state.parse_message_update({**json.loads(json.dumps(message)), **extra})

    def anything_stored(self):
        return {
            name: value
            for name, value in {
                'views': self.store._views,
                'synced': self.store._synced_message_views,
                'modals': self.store._modals,
                'dynamic': self.store._dynamic_items,
                'edits': getattr(self.store, '_message_edits', None),  # Only with the patch.
            }.items()
            if value
        }


@contextlib.asynccontextmanager
async def fake_discord():
    fake = FakeDiscord()
    adapter = async_context.get()
    adapter.request = fake.webhook_request
    try:
        yield fake
    finally:
        del adapter.request


async def settle():
    for _ in range(10):
        await asyncio.sleep(0)


async def until(condition):
    """Waits until something has happened that takes a short time, however slow the PC is."""
    for _ in range(300):
        if condition():
            break
        await asyncio.sleep(0.01)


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
