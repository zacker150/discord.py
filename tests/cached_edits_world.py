"""A client without a connection, and the few parts of Discord that change what it has in its cache.

`Discord` has the state at Discord. Each request of the library has two steps, `handle` (Discord does it, and sends the
event) and `reply`. Events wait in `events` until `deliver`. With `steps=True` the test takes each step itself.
"""

from __future__ import annotations

import asyncio
import collections
import copy
import functools

import discord
from discord.http import _Opening
from fakes import payloads
from fakes.clock import settle

BOT, GUILD, TEXT, FORUM, POST, MESSAGE, EVENT = 99, 1, 20, 22, 70, 100, 40
SOON = '2030-01-01T00:00:00+00:00'


def forum_tag(id, name=None):
    return dict(id=str(id), name=name or f't{id}', moderated=False, emoji_id=None, emoji_name=None)


def attachment(id, name):
    url = f'https://cdn.invalid/{name}'
    return dict(id=str(id), filename=name, size=1, url=url, proxy_url=url)


def poll(counts, final=False):
    """`counts` maps the IDs of answers to votes. Discord may leave out answers without votes."""
    counts = [dict(id=int(id), count=count, me_voted=False) for id, count in counts.items() if count]
    return dict(
        question=dict(text='?'),
        answers=[dict(answer_id=i, poll_media=dict(text=f'answer {i}')) for i in (1, 2, 3)],
        expiry=SOON,
        allow_multiselect=True,
        layout_type=1,
        results=dict(is_finalized=final, answer_counts=counts),
    )


def scheduled_event(**fields):
    data = dict(id=str(EVENT), guild_id=str(GUILD), channel_id=None, creator_id=str(BOT), name='party')
    data.update(scheduled_start_time=SOON, scheduled_end_time=SOON, privacy_level=2, status=1)
    data.update(entity_type=3, entity_id=None, entity_metadata=dict(location='here'), recurrence_rule=None)
    return dict(data, **fields)


class Request:
    def __init__(self, name, sent):
        self.name = name
        self.sent = sent
        self.handled = asyncio.get_running_loop().create_future()
        self.replied = asyncio.get_running_loop().create_future()

    async def handle(self):
        self.handled.set_result(None)
        await settle()

    async def refuse(self):
        self.handled.set_exception(discord.DiscordServerError(_Response(), 'refused'))
        await settle()

    async def reply(self):
        self.replied.set_result(None)
        await settle()


class _Response:
    status, reason = 500, 'Internal Server Error'


@functools.cache
def _payloads():
    """The message, post, forum and guild of a new world. Their checks take longer than most tests."""
    base = dict(guild_id=str(GUILD))
    return (
        payloads.message(MESSAGE, channel_id=str(TEXT), author=payloads.user(BOT, bot=True), **base),
        payloads.thread(POST, parent_id=str(FORUM), applied_tags=[], flags=0, **base),
        payloads.channel(FORUM, type=15, available_tags=[forum_tag(i) for i in range(1, 7)], **base),
        payloads.guild(GUILD, channels=[payloads.channel(TEXT)], members=[payloads.member(BOT), payloads.member(2)]),
    )


class Discord:
    """It stands in for the HTTPClient of the library."""

    def __init__(self, client, steps=False):
        self._opening = _Opening()
        self.steps = steps
        self.state = client._connection
        self.requests = []
        self.events = collections.deque()
        self.message, self.post, self.forum, self.guild = copy.deepcopy(_payloads())
        self.new_ids = iter(range(1000, 2000))
        self.event_fields = {}

    def emit(self, name, data):
        self.events.append((name, copy.deepcopy(data)))

    def deliver(self, count=None):
        """The next events arrive, or all of them."""
        for _ in range(len(self.events) if count is None else count):
            name, data = self.events.popleft()
            getattr(self.state, 'parse_' + name)(data)

    async def _request(self, name, work, sent=None):
        request = Request(name, sent)
        self.requests.append(request)
        if self.steps:
            await request.handled
        result = copy.deepcopy(work())
        if self.steps:
            await request.replied
        return result

    def change(self, kind, **fields):
        """Something about the message, post, forum or guild changes. The event has all of it."""
        data = getattr(self, kind)
        data.update(copy.deepcopy(fields))
        names = dict(message='message_update', post='thread_update', forum='channel_update', guild='guild_update')
        self.emit(names[kind], self.sent_guild() if kind == 'guild' else data)
        return data

    # What the library calls

    def pin_message(self, channel_id, message_id, reason=None):
        return self._request('pin', lambda: self._pinned(True))

    def unpin_message(self, channel_id, message_id, reason=None):
        return self._request('unpin', lambda: self._pinned(False))

    def _pinned(self, value):
        if self.message['pinned'] is not value:
            self.change('message', pinned=value)

    def get_message(self, channel_id, message_id):
        return self._request('get message', lambda: self.message)

    def vote(self, answer_id, user_id=2, added=True):
        where = dict(channel_id=str(TEXT), message_id=str(MESSAGE), guild_id=str(GUILD))
        name = 'message_poll_vote_add' if added else 'message_poll_vote_remove'
        self.emit(name, dict(where, user_id=str(user_id), answer_id=answer_id))

    def poll_result(self, total, answer_id, votes):
        """The message that tells the result. It is the only one that names the winner."""
        fields = dict(poll_question_text='?', total_votes=total, victor_answer_id=answer_id, victor_answer_votes=votes)
        fields = [dict(name=name, value=str(value), inline=False) for name, value in fields.items()]
        where = dict(channel_id=str(TEXT), message_id=str(MESSAGE), guild_id=str(GUILD))
        embeds = [dict(type='poll_result', fields=fields)]
        fields = dict(channel_id=str(TEXT), guild_id=str(GUILD), embeds=embeds, message_reference=where)
        self.emit('message_create', payloads.message(MESSAGE + 1, type=46, **fields))

    def end_poll(self, channel_id, message_id):
        """The reply comes from before the exact count, unless the test changes the poll before `reply`."""
        return self._request('end poll', lambda: self.message)

    def interest(self, user_id, added=True):
        name = 'guild_scheduled_event_user_add' if added else 'guild_scheduled_event_user_remove'
        self.emit(name, dict(guild_scheduled_event_id=str(EVENT), user_id=str(user_id), guild_id=str(GUILD)))

    def edit_scheduled_event(self, guild_id, event_id, reason=None, **fields):
        """Neither the reply nor the event has the number of interested users, unless `event_fields` has it."""
        data = scheduled_event(**self.event_fields, **{key: value for key, value in fields.items() if key in ('name', 'status')})
        self.emit('guild_scheduled_event_update', data)
        return self._request('edit event', lambda: data)

    def get_channel(self, channel_id):
        return self._request('get channel', lambda: self.post if channel_id == POST else self.forum)

    def edit_channel(self, channel_id, reason=None, **fields):
        return self._request('edit channel', lambda: self._edit_channel(channel_id, fields))

    def sent_guild(self):
        """Only the event of a login has everything that is in a guild."""
        login_only = ('channels', 'threads', 'members', 'presences', 'voice_states', 'stage_instances')
        login_only += ('guild_scheduled_events', 'soundboard_sounds', 'joined_at', 'large', 'unavailable', 'member_count')
        return {key: value for key, value in self.guild.items() if key not in login_only}

    def get_guild(self, guild_id, *, with_counts=True):
        return self._request('get guild', self.sent_guild)

    def edit_guild(self, guild_id, *, reason=None, **fields):
        def work():
            self.change('guild', **fields)
            return self.sent_guild()

        return self._request('edit guild', work, dict(fields, reason=reason))

    def _edit_channel(self, channel_id, fields):
        for tag in fields.get('available_tags', []):
            tag.setdefault('id', str(next(self.new_ids)))
            tag.update({key: str(tag[key]) for key in ('id', 'emoji_id') if tag[key] is not None})
        return self.change('post' if channel_id == POST else 'forum', **fields)


class World:
    """A client with one guild that has a text channel with one message, and a forum with one post. All are cached."""

    def __init__(self, steps=False, message={}, post={}, guild={}, events=(), **options):
        self.client = discord.Client(**{'intents': discord.Intents.all(), **options})
        self.state = self.client._connection
        self.dispatched = []
        self.state.dispatch = lambda *args: self.dispatched.append(args)
        self.discord = Discord(self.client, steps)
        self.discord.message.update(message)
        self.discord.post.update(post)
        self.discord.guild.update(copy.deepcopy(guild))
        self.state.http = self.discord
        self.state.user = discord.ClientUser(state=self.state, data=payloads.user(BOT, bot=True))
        guild = self.discord.guild
        guild['channels'].append({k: v for k, v in self.discord.forum.items() if k != 'guild_id'})
        guild['threads'].append({k: v for k, v in self.discord.post.items() if k != 'guild_id'})
        guild['guild_scheduled_events'].extend(events)
        self.state.parse_guild_create(copy.deepcopy(guild))
        self.state.parse_message_create(copy.deepcopy(self.discord.message))
        self.guild = self.client.get_guild(GUILD)
        self.message = self.state._get_message(MESSAGE)
        self.dispatched.clear()

    @property
    def post(self):
        return self.guild.get_thread(POST)

    @property
    def event(self):
        return self.guild.get_scheduled_event(EVENT)

    @property
    def forum(self):
        return self.guild.get_channel(FORUM)

    async def start(self, call):
        """A call of the app, in a task of its own. Returns the task and the request that it sent."""
        task = asyncio.ensure_future(call)
        await settle()
        return task, self.discord.requests[-1]
