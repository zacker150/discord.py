"""Discord's main gateway. Rules queue replies synchronously. Both transports drain the same queues."""

from __future__ import annotations

import asyncio
import functools
import json
import sys
import threading
import time
import zlib
from collections import deque
from contextlib import asynccontextmanager, contextmanager, nullcontext
from copy import deepcopy
from dataclasses import dataclass, field
from importlib import import_module
from types import SimpleNamespace
from typing import Any, AsyncIterator, Callable, Iterator, Optional
from unittest.mock import patch

import aiohttp
from aiohttp import web
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

if sys.version_info >= (3, 11):
    import asyncio as async_timeout
else:
    import async_timeout

from fakes import payloads
from fakes.messages import ARRIVALS

# Gateway Close Event Codes. 4007 and 4009 allow a new login only.
RECONNECT = {4000, 4001, 4002, 4003, 4005, 4007, 4008, 4009}
FATAL = {4004, 4010, 4011, 4012, 4013, 4014}
RESUMABLE = RECONNECT - {4001, 4005, 4007, 4009}

# Gateway / List of Intents. The second table overrides the first for DMs.
GROUPS = {
    0: 'GUILD_CREATE GUILD_UPDATE GUILD_DELETE GUILD_ROLE_CREATE GUILD_ROLE_UPDATE GUILD_ROLE_DELETE '
    'CHANNEL_CREATE CHANNEL_UPDATE CHANNEL_DELETE CHANNEL_PINS_UPDATE THREAD_CREATE THREAD_UPDATE THREAD_DELETE '
    'THREAD_LIST_SYNC THREAD_MEMBER_UPDATE THREAD_MEMBERS_UPDATE STAGE_INSTANCE_CREATE STAGE_INSTANCE_UPDATE '
    'STAGE_INSTANCE_DELETE VOICE_CHANNEL_STATUS_UPDATE VOICE_CHANNEL_START_TIME_UPDATE',
    1: 'GUILD_MEMBER_ADD GUILD_MEMBER_UPDATE GUILD_MEMBER_REMOVE THREAD_MEMBERS_UPDATE',
    2: 'GUILD_AUDIT_LOG_ENTRY_CREATE GUILD_BAN_ADD GUILD_BAN_REMOVE',
    3: 'GUILD_EMOJIS_UPDATE GUILD_STICKERS_UPDATE GUILD_SOUNDBOARD_SOUND_CREATE GUILD_SOUNDBOARD_SOUND_UPDATE '
    'GUILD_SOUNDBOARD_SOUND_DELETE GUILD_SOUNDBOARD_SOUNDS_UPDATE',
    4: 'GUILD_INTEGRATIONS_UPDATE INTEGRATION_CREATE INTEGRATION_UPDATE INTEGRATION_DELETE',
    5: 'WEBHOOKS_UPDATE',
    6: 'INVITE_CREATE INVITE_DELETE',
    7: 'VOICE_CHANNEL_EFFECT_SEND VOICE_STATE_UPDATE',
    8: 'PRESENCE_UPDATE',
    9: 'MESSAGE_CREATE MESSAGE_UPDATE MESSAGE_DELETE MESSAGE_DELETE_BULK',
    10: 'MESSAGE_REACTION_ADD MESSAGE_REACTION_REMOVE MESSAGE_REACTION_REMOVE_ALL MESSAGE_REACTION_REMOVE_EMOJI',
    11: 'TYPING_START',
    12: 'MESSAGE_CREATE MESSAGE_UPDATE MESSAGE_DELETE CHANNEL_PINS_UPDATE',
    13: 'MESSAGE_REACTION_ADD MESSAGE_REACTION_REMOVE MESSAGE_REACTION_REMOVE_ALL MESSAGE_REACTION_REMOVE_EMOJI',
    14: 'TYPING_START',
    15: '',
    16: 'GUILD_SCHEDULED_EVENT_CREATE GUILD_SCHEDULED_EVENT_UPDATE GUILD_SCHEDULED_EVENT_DELETE '
    'GUILD_SCHEDULED_EVENT_USER_ADD GUILD_SCHEDULED_EVENT_USER_REMOVE',
    20: 'AUTO_MODERATION_RULE_CREATE AUTO_MODERATION_RULE_UPDATE AUTO_MODERATION_RULE_DELETE',
    21: 'AUTO_MODERATION_ACTION_EXECUTION',
    24: 'MESSAGE_POLL_VOTE_ADD MESSAGE_POLL_VOTE_REMOVE',
    25: 'MESSAGE_POLL_VOTE_ADD MESSAGE_POLL_VOTE_REMOVE',
}
DM_BITS = {12, 13, 14, 25}
GUILD = {name: 1 << bit for bit, names in GROUPS.items() if bit not in DM_BITS for name in names.split()}
GUILD['THREAD_MEMBERS_UPDATE'] = 1 | 2
DM = {name: 1 << bit for bit in DM_BITS for name in GROUPS[bit].split()}
VALID = sum(1 << bit for bit in GROUPS)
PRIVILEGED = 2 | 256 | 32768


@dataclass
class Policy:
    """Session retention in seconds. See specs/fakes-gateway for measurements."""

    lifetime: float = 115


def require(valid, field):
    if not valid:
        raise ValueError(f'Invalid gateway {field}')


def packet(op, data=None, name=None, seq=None):
    if op == 0:
        require(isinstance(name, str) and type(seq) is int and seq > 0, 'dispatch name or sequence')
        validate_event(name, data)
    else:
        require(op in (1, 7, 9, 10, 11) and name is None and seq is None, 'control opcode or envelope')
        if op == 10:
            payloads.validate('hello', data)
        elif op == 9:
            require(type(data) is bool, 'invalid session flag')
        else:
            require(data is None, 'control data')
    return dict(op=op, d=data, t=name, s=seq)


def validate_event(name, data):
    # Core covers the common events. Check the remaining gateway replies here.
    require(isinstance(data, dict), 'dispatch data')
    if name == 'RESUMED':
        return
    if name == 'RATE_LIMITED':
        require(type(data['opcode']) is int and data['opcode'] == 8, 'limited opcode')
        require(type(data['retry_after']) is float and data['retry_after'] > 0, 'retry interval')
        require(isinstance(data['meta'], dict) and isinstance(data['meta'].get('nonce', ''), str), 'rate limit metadata')
        data = data['meta']
    elif name in ('GUILD_MEMBER_ADD', 'GUILD_MEMBER_UPDATE', 'GUILD_MEMBER_REMOVE'):
        payloads.validate('user', data['user'], allow_extra=True)
        if name != 'GUILD_MEMBER_REMOVE':
            member = {k: v for k, v in data.items() if k != 'guild_id'}
            if name == 'GUILD_MEMBER_UPDATE':
                require({'avatar', 'banner', 'roles', 'joined_at'} <= member.keys(), 'member update fields')
                member = dict(dict(flags=0, deaf=False, mute=False), **member)
            payloads.validate('member', member, allow_extra=True)
    elif name == 'THREAD_MEMBERS_UPDATE':
        require(
            isinstance(data['id'], str) and snow(data['id']) and type(data['member_count']) is int,
            'thread id or member count',
        )
        require(
            isinstance(data.get('removed_member_ids', []), list) and isinstance(data.get('added_members', []), list),
            'thread members',
        )
        for uid in data.get('removed_member_ids', []):
            require(isinstance(uid, str) and snow(uid), 'removed member id')
        for m in data.get('added_members', []):
            payloads.validate('thread_member', m, allow_extra=True)
            payloads.validate('member', m['member'], allow_extra=True)
            if m['presence'] is not None:
                payloads.validate('presence_update', m['presence'], allow_extra=True)
    elif name in ('MESSAGE_POLL_VOTE_ADD', 'MESSAGE_POLL_VOTE_REMOVE'):
        for key in ('user_id', 'channel_id', 'message_id'):
            require(isinstance(data[key], str) and snow(data[key]), key)
        require(type(data['answer_id']) is int, 'answer id')
        if 'guild_id' not in data:
            return
    else:
        kind = {
            'USER_UPDATE': 'user',
            'GUILD_UPDATE': 'guild',
            'MESSAGE_UPDATE': 'message_create',
            'CHANNEL_UPDATE': 'channel',
            'CHANNEL_CREATE': 'channel',
            'CHANNEL_DELETE': 'channel',
            'VOICE_STATE_UPDATE': 'voice_state',
            'INTERACTION_CREATE': 'interaction',
            'THREAD_CREATE': 'thread',
            'THREAD_UPDATE': 'thread',
        }.get(name, name.lower())
        payloads.validate(kind, data, allow_extra=True)
        return
    require(isinstance(data['guild_id'], str) and snow(data['guild_id']), 'guild id')


def snow(value):
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        value = int(value)
    return type(value) is int and 0 < value < 2**64


# Bot activity serializers include optional fields even when they are empty.
ACTIVITY_TEXT = {'url', 'state', 'platform', 'details', 'sync_id', 'session_id', 'state_url', 'details_url'}
ACTIVITY_OBJECTS = {'assets', 'timestamps', 'party', 'emoji'}
ACTIVITY_INTS = {'flags', 'status_display_type'}
ACTIVITY_KEYS = {'name', 'type', 'application_id', 'buttons'} | ACTIVITY_TEXT | ACTIVITY_OBJECTS | ACTIVITY_INTS


def presence(d):
    return (
        isinstance(d, dict)
        and 'afk' in d
        and 'since' in d
        and 'status' in d
        and isinstance(d.get('activities'), list)
        and all(
            isinstance(a, dict)
            and isinstance(a.get('name'), str)
            and type(a.get('type')) is int
            and a['type'] in range(6)
            and a.keys() <= ACTIVITY_KEYS
            and all(a[k] is None or isinstance(a[k], str) for k in ACTIVITY_TEXT & a.keys())
            and all(isinstance(a[k], dict) for k in ACTIVITY_OBJECTS & a.keys())
            and all(type(a[k]) is int for k in ACTIVITY_INTS & a.keys())
            and ('application_id' not in a or snow(a['application_id']))
            and ('buttons' not in a or isinstance(a['buttons'], list))
            for a in d['activities']
        )
    )


def prune(times, now, seconds):
    while times and now >= times[0] + seconds:
        times.popleft()


class Gateway:
    """One application, including its disconnected sessions and shared rate limits.

    voice answers opcode 4. It is a callback that returns the events, or the bot's fakes.voice.Placement
    objects, one per guild. With these a session that ends takes the bot out of the voice channels that it
    joined, and Guild Create says where the bot is. The other sessions of this bot hear of it, as was measured.
    On the real Discord the other bots in the guild do, too: pass (VOICE_STATE_UPDATE, place.state) to their fakes.
    """

    def __init__(
        self,
        now: Callable[[], float],
        guilds=(),
        *,
        token='test',
        bot_id=1,
        privileged=0,
        max_concurrency=1,
        interval=41250,
        timeout=None,
        policy=None,
        shard_multiple=1,
        voice=None,
    ):
        self.now = now
        self.guilds = {str(g['id']): g for g in guilds}
        self.token = token
        self.user = payloads.user(bot_id, bot=True)
        self.privileged = privileged
        self.max_concurrency = max_concurrency
        self.shard_multiple = shard_multiple
        # The measured connection advertised 41.25 s and closed after about 60 s.
        self.interval = interval
        # Allow at least one second of scheduling slack on short test intervals.
        self.timeout = max(interval * 60 / 41250, interval / 1000 + 1) if timeout is None else timeout
        self.policy: Policy = policy or Policy()
        self.places = {} if voice is None or callable(voice) else {place.guild: place for place in voice}
        self.voice = voice
        self.url = 'ws://127.0.0.1/gw'
        self.resume_url = 'ws://127.0.0.1/resume'
        self.sessions: dict[str, Session] = {}
        self.connections: list[Connection] = []
        self.active: set[Connection] = set()
        self.resume_urls: dict[int, str] = {}
        self.violations: list[str] = []
        self.starts: deque = deque()
        self.buckets: dict[int, float] = {}
        self.started = set()
        self.requests: dict[str, float] = {}
        self.revoked = False
        self.wake: Optional[Callable] = None  # Server sends the events that other connections got

    def check(self, *expected):
        if self.violations != list(expected):
            raise AssertionError(self.violations)
        self.violations.clear()

    def limit(self):
        now = self.now()
        prune(self.starts, now, 86400)
        total = 1000 if len(self.guilds) <= 150000 else max(2000, int(len(self.guilds) / 200))
        left = self.starts[0] + 86400 - now if self.starts else 86400
        return dict(
            total=total,
            remaining=max(0, total - len(self.starts)),
            reset_after=round(left * 1000),
            max_concurrency=self.max_concurrency,
        )

    def connect(self, url=None, *, first: Optional[int] = 10):
        conn = Connection(self, URL(url or self.url))
        conn.hello = first == 10
        self.connections.append(conn)
        self.active.add(conn)
        if conn.version is None or conn.version < 6:
            conn.reject(4012, 'version')
        elif conn.encoding != 'json' or conn.compression not in (None, 'zlib-stream', 'zstd-stream'):
            conn.reject(4002, 'encoding or compression')
        elif first == 10:
            conn.out.append(packet(10, dict(heartbeat_interval=self.interval)))
        elif first == 7:
            conn.signal(7)
        elif first is not None:
            conn.close(first)
        return conn

    def tick(self):
        now = self.now()
        for c in tuple(self.active):
            if now > c.deadline:
                c.reject(1000, 'heartbeat timeout')
        for session in self.sessions.values():
            session.expire(now)

    def place(self, data, session=None):
        """Move the bot for one of its sessions.

        Measured: a leave by a session that didn't join does nothing. A join by another one brings both events, for the
        channel that the bot is in and for another one. A mute was not measured. Here the bot's place in voice belongs to
        the session that asked last.
        """
        if callable(self.voice):
            return self.voice(data)
        guild = str(data['guild_id'])
        place = self.places.get(guild)
        if place is None:
            return []
        if session is None:
            return place.update(data)
        owner = next((s for s in self.sessions.values() if guild in s.voice), None)
        if data['channel_id'] is None:
            if owner not in (None, session):
                return []
            session.voice.discard(guild)
        else:
            if owner:
                owner.voice.discard(guild)
            session.voice.add(guild)
        return place.update(data, session=session.id)

    def tell(self, events):
        for name, data in events:
            self.dispatch(name, data)
        if events and self.wake:
            self.wake()

    def dispatch(self, name, data):
        """Route an externally supplied event, including to disconnected sessions."""
        for session in self.sessions.values():
            session.expire(self.now())
            if session.alive:
                session.route(name, data)

    def publish(self, name, data):
        """Route an event of a MessageStore, with what Message Create Extra Fields adds to it in a guild.

        A channel that belongs to no guild of this gateway is a DM. The optional channel_type is left out.
        """
        channel = data['channel_id']
        for guild in self.guilds.values():
            if any(c['id'] == channel for c in (*guild.get('channels', ()), *guild.get('threads', ()))):
                data = self.in_guild(name, data, guild)
                break
        if name == 'MESSAGE_UPDATE':
            data = dict(data, tts=False)
        self.dispatch(name, data)

    @staticmethod
    def in_guild(name, data, guild):
        data = dict(data, guild_id=guild['id'])
        if name == 'MESSAGE_DELETE':
            return data
        author = data['author']['id']
        ids = {author, *(user['id'] for user in data['mentions'])}
        # Only GUILD_ events have pending members, says the Guild Member Object.
        members = {
            m['user']['id']: {k: v for k, v in m.items() if k not in ('user', 'pending')}
            for m in guild.get('members', ())
            if m['user']['id'] in ids
        }
        if author in members and 'webhook_id' not in data:
            data['member'] = members[author]
        data['mentions'] = [
            dict(user, member=members[user['id']]) if user['id'] in members else user for user in data['mentions']
        ]
        if 'message_reference' in data:
            data['message_reference'] = dict(data['message_reference'], guild_id=guild['id'])
        return data

    def delete(self, guild_id, *, outage):
        key = str(guild_id)
        data: dict = dict(id=key)
        if outage:
            self.guilds[key] = payloads.unavailable_guild(key)
            data['unavailable'] = True
        else:
            del self.guilds[key]
        self.dispatch('GUILD_DELETE', data)

    def join(self, guild):
        data = {k: v for k, v in guild.items() if k != 'unavailable'}
        self.guilds[str(data['id'])] = data
        self.dispatch('GUILD_CREATE', data)

    def available(self, guild):
        self.guilds[str(guild['id'])] = dict(guild, unavailable=False)
        self.dispatch('GUILD_CREATE', self.guilds[str(guild['id'])])


class Session:
    def __init__(self, c, d):
        self.gateway: Gateway = c.gateway
        self.id = str(len(self.gateway.sessions) + 1)
        self.gateway.sessions[self.id] = self
        self.connection: Optional[Connection] = c
        self.version = c.version
        self.encoding = c.encoding
        self.shard, self.count = d.get('shard', [0, 1])
        self.resume_url = self.gateway.resume_urls.get(self.shard, self.gateway.resume_url)
        self.compression = c.compression
        self.threshold = d.get('large_threshold', 50)
        self.intents = d['intents']
        self.presence = d.get('presence')
        self.status_times: deque = deque()  # Measured: a RESUME goes on counting
        self.voice = set()  # guilds in which it joined a voice channel
        self.alive = True
        self.disconnected: Optional[float] = None
        self.events: list[dict] = []
        self.delivered: set[int] = set()
        self.min_seq = 1

    @property
    def alive(self):
        return self._alive

    @alive.setter
    def alive(self, value):
        self._alive = value
        if not value:
            # Voice Close Event Codes, 4014: 'the main gateway session was dropped'. Measured for a session that
            # the bot closed with 1000 (6 of 6): the bot's other sessions get the state event within 0.2 s.
            # How it is for sessions that end in another way was not measured. Here it is the same.
            guilds, self.voice = self.voice, set()
            for guild in guilds:
                self.gateway.tell(self.gateway.places[guild].drop())

    def expire(self, now=None):
        """Force expiry, or check a configured deadline at now."""
        if now is not None:
            if not self.alive or self.disconnected is None:
                return
            lifetime = self.gateway.policy.lifetime
            if now < self.disconnected + lifetime:
                return
        if self.connection:
            self.connection.close(4009)
        self.alive = False

    def owns(self, gid):
        return (int(gid) >> 22) % self.count == self.shard if gid is not None else self.shard == 0

    def emit(self, name, data):
        event = packet(0, deepcopy(data), name, len(self.events) + 1)
        self.events.append(event)
        if self.connection is not None:
            self.connection.enqueue(event)

    def route(self, name, data: dict):
        gid = data.get('id') if name in ('GUILD_CREATE', 'GUILD_UPDATE', 'GUILD_DELETE') else data.get('guild_id')
        if not self.owns(gid):
            return
        required = GUILD.get(name, 0) if gid is not None else DM.get(name, GUILD.get(name, 0))
        me = self.gateway.user['id']
        if name == 'GUILD_MEMBER_UPDATE' and data['user']['id'] == me:
            required = 0
        if name == 'THREAD_MEMBERS_UPDATE' and not self.intents & 2:
            if me not in data.get('removed_member_ids', []) and not any(
                m.get('user_id') == me for m in data.get('added_members', [])
            ):
                return
        if required and not self.intents & required:
            return
        if name == 'GUILD_CREATE' and not data.get('unavailable'):
            data = self.initial(data)
        if name in ('MESSAGE_CREATE', 'MESSAGE_UPDATE') and gid is not None and not self.intents & 32768:
            data = self.redact(data, me)
        if name == 'AUTO_MODERATION_ACTION_EXECUTION' and self.intents & 32768 == 0:
            # The docs promise 'empty values', but not whether matched_content is then '' or null.
            data = dict(data, content='', matched_content='')
        self.emit(name, data)

    def redact(self, data, me):
        data = dict(data)
        if data.get('author', {}).get('id') != me and not any(m['id'] == me for m in data.get('mentions', [])):
            data.update(content='', embeds=[], attachments=[], components=[])
            data.pop('poll', None)
        if data.get('referenced_message'):
            data['referenced_message'] = self.redact(data['referenced_message'], me)
        if 'message_snapshots' in data:
            data['message_snapshots'] = [
                dict(item, message=self.redact(item['message'], me)) for item in data['message_snapshots']
            ]
        return data

    def initial(self, g) -> dict:
        size = g['member_count']
        large = size > self.threshold
        restricted = not self.intents & 256 or size > 75000
        voice = {v['user_id'] for v in g['voice_states']}
        online = {p['user']['id'] for p in g['presences'] if p['status'] != 'offline'}

        def include(m):
            uid = m['user']['id']
            if uid in voice or uid == self.gateway.user['id']:
                return True
            return not restricted and (not large or uid in online or m['roles'] or m.get('nick'))

        members = [m for m in g['members'] if include(m)]
        ids = {m['user']['id'] for m in members}
        presences = [p for p in g['presences'] if p['user']['id'] in ids and (not large or p['status'] != 'offline')]
        place = self.gateway.places.get(g['id'])
        if place and place.channel:
            g = dict(g, voice_states=[s for s in g['voice_states'] if s['user_id'] != place.user] + [place.state])
        states = [{k: v for k, v in state.items() if k != 'guild_id'} for state in g['voice_states']]
        return dict(g, large=large, members=members, presences=presences, voice_states=states)


class Connection:
    """Server end of one WebSocket. An integer in out is a close code."""

    def __init__(self, gateway: Gateway, url):
        self.gateway = gateway
        self.url = url.with_query(None)
        version = url.query.get('v', '6')
        try:
            self.version = int(version) if version.isascii() and version.isdecimal() else None
        except ValueError:
            self.version = None
        self.encoding = url.query.get('encoding', 'json')
        self.compression = url.query.get('compress')
        self.packets = False  # `compress` in IDENTIFY
        self.takes_voice = True  # Measured: opcode 4 between IDENTIFY and READY is ignored. After RESUME it isn't.
        self.open = True
        self.owed = False
        self.session: Optional[Session] = None
        self.received: list[dict] = []
        self.out: list[Any] = []
        self.times: deque = deque()
        self.client_code: Optional[int] = None
        self.buffered = False
        self.loopback = False
        self.hello = self.manual_members = self.manual_guilds = False
        self.login: Any = None  # answers the login, see Plan
        self.sent: set[int] = set()
        self.restart_timer()

    def enqueue(self, event):
        self.out.append(deepcopy(event))
        if not self.buffered:
            self.deliver(event['s'])

    def deliver(self, seq):
        if seq is not None:
            self.sent.add(seq)

    def data(self, op):
        return [m['d'] for m in self.received if m['op'] == op]

    def restart_timer(self):
        self.deadline = self.gateway.now() + self.gateway.timeout

    def signal(self, op, data=None):
        if not self.open or op not in (1, 7, 9):
            raise ValueError('Expected opcode 1, 7 or 9 on an open connection')
        if op == 1:
            self.owed = True
        if op == 9:
            require(type(data) is bool, 'invalid session flag')
            if not data and self.session:
                self.session.alive = False
                self.session.connection = None
                self.session = None
        self.out.append(packet(op, data))

    def close(self, code=4000, *, client=False):
        if not self.open:
            return
        self.open = False
        self.gateway.active.discard(self)
        self.owed = False
        if client:
            self.client_code = code
            keep = code not in (1000, 1001)
        else:
            self.out.append(code)
            keep = code in RESUMABLE or code in (1000, 1006)
        if self.session and self.session.connection is self:
            self.session.connection = None
            self.session.alive = keep and self.session.alive
            self.session.delivered.update(self.sent)
            self.session.disconnected = self.gateway.now()

    def reject(self, code, reason):
        self.gateway.violations.append(reason)
        self.close(code)
        if code == 4002 and reason != 'decode' and self.session:
            self.session.expire()

    def invalid(self, reason):
        self.reject(4001, reason)

    def receive(self, raw):
        """Queue the response and return any other connection that needs flushing."""
        if not self.open:
            raise ConnectionResetError
        if self.gateway.now() > self.deadline:
            return self.reject(1000, 'heartbeat timeout')
        try:
            if not isinstance(raw, str):
                raise ValueError
            obj = json.loads(raw, parse_constant=reject_constant)
            if (
                not isinstance(obj, dict)
                or type(obj.get('op')) is not int
                or 'd' not in obj
                or obj.get('s') is not None
                or obj.get('t') is not None
            ):
                raise ValueError
        except (ValueError, RecursionError):
            return self.reject(4002, 'decode')
        now = self.gateway.now()
        self.received.append(obj)
        op, d = obj['op'], obj['d']
        if not self.hello:
            return self.reject(4003, 'command before HELLO')
        if op in (31, 43):
            return self.invalid(f'opcode {op} not modelled')
        if op == 1:
            if d is not None and (type(d) is not int or d < 0):
                return self.invalid('heartbeat sequence')
            # Before RESUME a heartbeat can report a cursor from another connection.
            # Afterwards the heartbeat thread can lag behind the event reader.
            if self.session and d is not None:
                if d in self.sent:
                    self.session.min_seq = max(self.session.min_seq, d)
                else:
                    self.gateway.violations.append('heartbeat sequence')
            self.restart_timer()
            self.owed = False
            self.out.append(packet(11))
            return
        prune(self.times, now, 60)
        if len(self.times) >= 120:
            return self.reject(4008, 'event rate')
        self.times.append(now)
        if op not in (2, 3, 4, 6, 8):
            return self.reject(4001, 'opcode')
        if not isinstance(d, dict):
            return self.reject(4002, 'data')
        if op in (2, 6):
            if self.session:
                return self.reject(4005, 'duplicate login')
            answer = self.login(op, d) if callable(self.login) else self.login
            if answer is not None:
                return self.refuse(answer, d)
            if op == 6:
                return self.resume(d)
            if self.gateway.revoked or d.get('token') != self.gateway.token:
                return self.reject(4004, 'authentication')
            return self.identify(d)
        if not self.session:
            return self.reject(4003, 'unauthenticated')
        if op == 8:
            return self.members(d, self.session)
        if op == 3:
            d = self.normalize_presence(d)
            if not presence(d):
                return self.reject(4002, 'presence')
            times = self.session.status_times
            if times and now >= times[0] + 20:
                times.clear()
            if len(times) >= 5:
                return
            times.append(now)
            if d['status'] not in ('online', 'idle', 'dnd', 'offline', 'invisible'):
                d = dict(d, status='online')
            self.session.presence = d
        if op == 4:
            if (
                not snow(d.get('guild_id'))
                or 'channel_id' not in d
                or (d['channel_id'] is not None and not snow(d['channel_id']))
                or any(type(d.get(k)) is not bool for k in ('self_deaf', 'self_mute'))
            ):
                return self.invalid('voice')
            if not self.takes_voice or not self.session.owns(d['guild_id']) or str(d['guild_id']) not in self.gateway.guilds:
                return
            if self.gateway.voice is None:
                return self.invalid('voice placement not modelled')
            self.gateway.tell(self.gateway.place(d, self.session))

    def refuse(self, answer, d):
        """Discord doesn't want this login.

        The docs don't say which refused logins count as session starts. Measured: 4013 does, 4010 doesn't (6 of 6
        each, specs/discord-behaviour.md). The other codes were not measured. Here they don't.
        """
        if answer == 9:
            return self.signal(9, False)
        if answer == 4013 and 'session_id' not in d:
            self.gateway.starts.append(self.gateway.now())
        self.close(answer)
        session = self.gateway.sessions.get(str(d.get('session_id')))
        if session and answer not in RESUMABLE:
            session.expire()

    @staticmethod
    def normalize_presence(activity, *, initial=False):
        if isinstance(activity, dict) and 'game' in activity and 'activities' not in activity:
            game = activity['game']
            if initial and game is None:
                activity = {'since': None, 'afk': False, **activity}
            return dict(activity, activities=[] if game is None else [game])
        return activity

    def identify(self, d):
        props = d.get('properties')
        if 'properties' in d and props is None:
            return self.signal(9, False)
        if 'presence' in d:
            d = dict(d, presence=self.normalize_presence(d['presence'], initial=True))
        threshold = d.get('large_threshold', 50)
        if type(threshold) is not int or not 50 <= threshold <= 250:
            return self.invalid('large_threshold must be an integer from 50 to 250')
        if (
            not isinstance(props, dict)
            or not all(isinstance(props.get(k, props.get('$' + k)), str) for k in ('os', 'browser', 'device'))
            or type(d.get('compress', False)) is not bool
            or type(d.get('capabilities', 0)) is not int
            or ('presence' in d and not presence(d['presence']))
        ):
            return self.invalid('identify fields')
        gw = self.gateway
        intents = d.get('intents')
        if type(intents) is not int or intents & ~VALID:
            gw.starts.append(gw.now())  # Measured, see refuse()
            return self.reject(4013, 'intents')
        if intents & PRIVILEGED & ~gw.privileged:
            return self.reject(4014, 'privileged intents')
        pair = d.get('shard', [0, 1])
        if (
            not isinstance(pair, list)
            or len(pair) != 2
            or not all(type(i) is int for i in pair)
            or not 0 <= pair[0] < pair[1]
            or pair[1] % gw.shard_multiple
        ):
            return self.reject(4010, 'shard')
        shard, count = pair
        guilds = [g for k, g in gw.guilds.items() if (int(k) >> 22) % count == shard]
        if len(guilds) > 2500 or (len(gw.guilds) >= 2500 and count == 1):
            return self.reject(4011, 'sharding required')
        now = gw.now()
        limit = gw.limit()
        gw.starts.append(now)
        if limit['remaining'] <= 1:
            gw.revoked = True
            for c in gw.connections:
                if c is not self and c.open:
                    c.close(4004)
            for session in gw.sessions.values():
                session.alive = False
            return self.reject(4004, 'daily identifies')
        key = shard % gw.max_concurrency
        if key in gw.buckets and now < gw.buckets[key] + 5:
            gw.violations.append('identify rate')
            return self.signal(9, False)
        previous = shard // gw.max_concurrency * gw.max_concurrency
        if previous and sum(1 for i, n in gw.started if n == count and i < previous) < previous:
            gw.violations.append('shard order')
        gw.buckets[key] = now
        gw.started.add((shard, count))
        self.packets = d.get('compress', False)
        self.takes_voice = not self.buffered  # Otherwise READY goes out later
        self.sent.clear()
        session = self.session = Session(self, d)
        ready = dict(
            v=self.version,
            user=gw.user,
            guilds=[payloads.unavailable_guild(g['id']) for g in guilds],
            session_id=session.id,
            resume_gateway_url=session.resume_url,
            application=dict(id=gw.user['id'], flags=0, flags_new='0'),
        )
        if 'shard' in d:
            ready['shard'] = pair
        session.emit('READY', ready)
        if self.manual_guilds:
            return
        for g in guilds:
            if g.get('unavailable'):
                session.route('GUILD_DELETE', payloads.unavailable_guild(g['id']))
            else:
                session.route('GUILD_CREATE', g)

    def resume(self, d):
        if 'session_id' not in d:
            return
        if self.gateway.revoked or d.get('token') != self.gateway.token:
            self.gateway.violations.append('authentication')
            return self.signal(9, False)
        sid, seq = d['session_id'], d.get('seq')
        if not isinstance(sid, str) or type(seq) is not int:
            self.gateway.violations.append('resume fields')
            return self.signal(9, False)
        session = self.gateway.sessions.get(sid)
        if session:
            session.expire(self.gateway.now())
        if not session or not session.alive:
            return self.signal(9, False)
        if (session.version, session.encoding) != (self.version, self.encoding):
            self.gateway.violations.append('resume parameters')
            return self.signal(9, False)
        if session.compression != self.compression:
            self.gateway.violations.append('resume compression')
        if seq not in session.delivered and not (session.connection and seq in session.connection.sent):
            self.gateway.violations.append('resume sequence')
            return self.signal(9, False)
        if seq < session.min_seq:
            return self.signal(9, False)
        previous = session.connection
        if previous:
            session.delivered.update(previous.sent)
            previous.session = None
            previous.signal(9, False)
        self.session = session
        self.sent.clear()
        self.deliver(seq)
        session.connection = self
        session.disconnected = None
        for event in session.events[seq:]:
            self.enqueue(event)
        session.emit('RESUMED', {})
        # Discord counts the replay even if the socket breaks before the client reads it.
        session.min_seq = len(session.events)
        return previous

    def members(self, d, session):
        gid = str(d.get('guild_id'))
        g = self.gateway.guilds.get(gid)
        if snow(d.get('guild_id')) and not g:
            return
        if 'query' not in d and 'user_ids' not in d:
            return self.reject(4002, 'member request')
        if (
            not snow(d.get('guild_id'))
            or not g
            or not session.owns(gid)
            or type(d.get('presences', False)) is not bool
            or type(d.get('limit', 0)) is not int
            or d.get('limit', 0) < 0
            or ('query' in d) == ('user_ids' in d)
        ):
            return self.invalid('member request')
        meta: dict = dict(guild_id=gid)
        nonce = d.get('nonce')
        if (
            isinstance(nonce, str)
            and len(nonce.encode(errors='replace')) <= 32
            and not any(0xD800 <= ord(c) <= 0xDFFF for c in nonce)
        ):
            meta['nonce'] = nonce
        found = g.get('members', [])
        if 'query' in d:
            q, limit = d['query'], d.get('limit')
            if not isinstance(q, str) or type(limit) is not int or limit < 0:
                return self.invalid('member query')
            if not q and not session.intents & 2:
                return self.invalid('members intent')
            if g.get('unavailable') or self.manual_members:
                return
            if not q and not limit:
                now = self.gateway.now()
                until = self.gateway.requests.get(gid, now)
                if until > now:
                    session.emit('RATE_LIMITED', dict(opcode=8, retry_after=float(until - now), meta=meta))
                    return
                self.gateway.requests[gid] = now + 30
            else:
                normalize = str.casefold
                found = [m for m in found if normalize(m['user']['username']).startswith(normalize(q))]
                found = found[: min(limit or 100, 100) if q else limit]
        else:
            ids = d['user_ids']
            if not isinstance(ids, list):
                ids = [ids]
            if not all(snow(i) for i in ids):
                return self.invalid('user ids')
            if g.get('unavailable') or self.manual_members:
                return
            lookup = {m['user']['id']: m for m in found}
            found = []
            missing = []
            for key in map(str, ids):
                member = lookup.pop(key, None)
                if member is None:
                    missing.append(key)
                elif len(found) < 100:
                    found.append(member)
            if missing:
                meta['not_found'] = missing
        count = max(1, (len(found) + 999) // 1000)
        for index in range(count):
            members = found[index * 1000 : (index + 1) * 1000]
            chunk = dict(meta, members=members, chunk_index=index, chunk_count=count)
            if d.get('presences') and session.intents & 256:
                uids = {m['user']['id'] for m in members}
                chunk['presences'] = [p for p in g['presences'] if p['user']['id'] in uids]
            session.emit('GUILD_MEMBERS_CHUNK', chunk)


def reject_constant(value):
    raise ValueError(value)


@dataclass
class Plan:
    """One connection attempt. Select replies by event name, or by control opcode.

    login answers IDENTIFY or RESUME with a close code, or with INVALID_SESSION if it is 9. It can also be a
    function that gets the opcode and data of the login, and returns one of these or None. The gates hold what
    the server does until a test sets them: hello_gate the first packet or close code, and close_gate the end of
    the client's close() in memory.
    """

    refuse: Optional[int] = None
    first: Optional[int] = 10
    login: Any = None
    hold: set = field(default_factory=set)
    lose: set = field(default_factory=set)
    intercept: Optional[Callable] = None
    blackhole: bool = False
    broken: bool = False
    close_gate: Optional[asyncio.Event] = None
    hello_gate: Optional[asyncio.Event] = None
    pause_gate: Optional[asyncio.Event] = None
    proxy_close: Optional[Callable[[int], int]] = None
    reset_on: Optional[int] = None
    manual_members: bool = False
    manual_guilds: bool = False

    def unblock(self):
        for gate in (self.hello_gate, self.pause_gate, self.close_gate):
            if gate:
                gate.set()


class Wire:
    """Shared delivery and fault injection. A held packet hasn't entered the compressor yet."""

    def __init__(self, conn: Connection, plan: Plan, socket=None, peers=()):
        self.peers = peers
        self.conn = conn
        conn.buffered = True
        conn.loopback = socket is not None
        conn.manual_members = plan.manual_members
        conn.manual_guilds = plan.manual_guilds
        conn.login = plan.login
        conn.hello = False
        self.check: Optional[Callable] = None
        self.failure: Optional[Exception] = None
        self.plan = plan
        self.socket = socket
        self.transport: Any = None
        self.held: list[dict] = []
        self.messages: asyncio.Queue = asyncio.Queue()
        self.paused: Optional[asyncio.Event] = None
        self.reading = False
        self.pings = self.pongs = 0
        self.changed = asyncio.Event()  # For seen(). Polling would delay each HTTP reply by a timer tick.
        self.closed = False
        self.close_code: Optional[int] = None
        self.encoder: Any = None
        self.lock = asyncio.Lock()
        if conn.compression == 'zlib-stream':
            self.encoder = zlib.compressobj()
            self.mode = zlib.Z_SYNC_FLUSH
        elif conn.compression == 'zstd-stream':
            if sys.version_info >= (3, 14):
                self.encoder = import_module('compression.zstd').ZstdCompressor()
                self.mode = self.encoder.FLUSH_BLOCK
            else:
                zstd = import_module('zstandard')
                self.encoder = zstd.ZstdCompressor().compressobj()
                self.mode = zstd.COMPRESSOBJ_FLUSH_BLOCK

    def finish(self, code, *, discard=False):
        self.closed = True
        self.changed.set()
        self.close_code = code
        self.held.clear()
        self.plan.unblock()
        self.resume()
        self.encoder = self.transport = self.socket = None
        self.conn.out.clear()
        while not self.messages.empty():
            self.messages.get_nowait()
        if not self.conn.loopback:
            if code != 1006 and not discard:
                self.messages.put_nowait(aiohttp.WSMessage(aiohttp.WSMsgType.CLOSE, code, ''))
            self.messages.put_nowait(aiohttp.WSMessage(aiohttp.WSMsgType.CLOSED, None, ''))

    async def flush(self):
        if self.check and self.conn.gateway.violations:
            self.check(None)
        if self.plan.hello_gate and not self.plan.hello_gate.is_set():
            return
        async with self.lock:
            while self.conn.out and not self.closed:
                items, self.conn.out = self.conn.out, []
                for item in items:
                    if self.closed:
                        return
                    if isinstance(item, int):
                        if self.plan.proxy_close:
                            try:
                                item = self.plan.proxy_close(item)
                            except Exception as exc:
                                await self.failed(exc)
                                raise
                        socket, transport = self.socket, self.transport
                        self.finish(item)
                        if socket is not None:
                            if item == 1006:
                                transport.abort()
                            else:
                                await socket.close(code=item)
                        return
                    key = item['t'] or item['op']
                    if key in self.plan.hold:
                        self.held.append(item)
                    elif key not in self.plan.lose:
                        await self.deliver(item)

    async def release(self, index=0):
        async with self.lock:
            if not self.closed:
                await self.deliver(self.held.pop(index))

    async def deliver(self, item):
        if self.closed:
            return
        if item['op'] == 10:
            self.conn.hello = True
            self.conn.restart_timer()
        if item['t'] == 'READY':
            self.conn.takes_voice = True
        raw = json.dumps(item, separators=(',', ':'))
        data: Any = raw
        if self.encoder:
            data = self.encoder.compress(raw.encode()) + self.encoder.flush(self.mode)
        elif self.conn.packets and item['t'] in ('READY', 'GUILD_CREATE'):
            # Measured: each is a zlib stream of its own. Other messages stay text, a MESSAGE_CREATE up to 2,881
            # bytes at least. Not measured: larger ones, and events that are repeated after a RESUME. They are text here.
            data = zlib.compress(raw.encode())
        if self.socket is None:
            kind = aiohttp.WSMsgType.TEXT if isinstance(data, str) else aiohttp.WSMsgType.BINARY
            self.messages.put_nowait((aiohttp.WSMessage(kind, data, ''), item['s']))
            return
        if isinstance(data, str):
            await self.socket.send_str(data)
        else:
            await self.socket.send_bytes(data)
        self.conn.deliver(item['s'])

    async def seen(self):
        """Wait until the client has handled everything that was sent so far, or has left.

        What it sent meanwhile has arrived by then. On loopback this is a WebSocket ping (RFC 6455, section
        5.5.2), which aiohttp answers when the client reads the next message. Discord's docs mention no pings.
        """
        await self.flush()
        if self.socket is None:
            return await self.when(lambda: self.reading and self.messages.empty())
        self.pings += 1
        number = self.pings
        try:
            await self.socket.ping(str(number).encode())
        except ConnectionError:
            pass  # The client is leaving. The task that reads from it notices that.
        await self.when(lambda: self.pongs >= number)

    async def when(self, condition):
        while not self.closed and not condition():
            self.changed.clear()
            await self.changed.wait()

    def pause(self):
        """Leave what the client sends unread from now on, even a close frame, as a server that hangs does."""
        self.paused = asyncio.Event()
        if self.transport:
            self.transport.pause_reading()

    def resume(self):
        if self.paused:
            self.paused.set()
            if self.transport and not self.transport.is_closing():
                self.transport.resume_reading()

    async def unpause(self):
        if self.paused:
            await self.paused.wait()
        gate = self.plan.pause_gate
        if gate and not gate.is_set():
            if self.transport:
                self.transport.pause_reading()
            try:
                await gate.wait()
            finally:
                if self.transport and not self.transport.is_closing():
                    self.transport.resume_reading()

    async def send_str(self, data):
        await self.unpause()
        if self.closed or self.plan.broken:
            raise ConnectionResetError
        if self.plan.blackhole:
            return
        try:
            previous = self.conn.receive(data)
            if self.check and self.conn.gateway.violations:
                self.check(None)
            if self.plan.reset_on is not None and self.conn.received and self.conn.received[-1]['op'] == self.plan.reset_on:
                return await self.abort()
            if self.plan.intercept:
                await self.plan.intercept(self)
        except Exception as exc:
            await self.failed(exc)
            raise
        await self.flush()
        # A successful takeover also queues INVALID_SESSION on the old socket.
        if previous is not None:
            for peer in self.peers:
                if peer.conn is previous:
                    await peer.flush()
                    break

    async def failed(self, exc):
        self.failure = exc
        await self.abort()
        if self.check:
            self.check(exc)

    async def receive(self, timeout=None):
        if self.messages.empty():
            if self.closed:
                return aiohttp.WSMessage(aiohttp.WSMsgType.CLOSED, None, '')
            self.reading = True
            self.changed.set()
            try:
                # As in aiohttp. Before Python 3.12 wait_for() passes the item on later, and can swallow a cancellation.
                async with async_timeout.timeout(timeout):
                    item = await self.messages.get()
            finally:
                self.reading = False
        else:
            item = self.messages.get_nowait()
        if not isinstance(item, aiohttp.WSMessage):
            item, seq = item
            self.conn.deliver(seq)
        if item.type == aiohttp.WSMsgType.CLOSED:
            self.messages.put_nowait(item)
        return item

    async def close(self, code=1000):
        if self.plan.close_gate:
            await self.plan.close_gate.wait()
        if not self.closed:
            self.conn.close(code, client=True)
            self.finish(code, discard=True)

    async def abort(self):
        if not self.closed:
            self.conn.close(1006, client=True)
            if self.transport:
                self.transport.abort()
            self.finish(1006, discard=True)


class Server:
    """Use memory() as ws_connect, mount handle on an app, or use async with for loopback."""

    def __init__(self, gateway: Gateway, *plans):
        self.gateway = gateway
        self.plans = deque(plans)
        self.hosts: dict[str, Plan] = {}
        self.history: list[str] = []
        self.wires: list[Wire] = []
        self.errors: list[Exception] = []
        self.tasks: set[asyncio.Task] = set()
        self.flushes: set[asyncio.Task] = set()
        self.runner: Optional[web.AppRunner] = None
        self.check: Optional[Callable] = None
        gateway.wake = self.wake

    def link(self, *stores, event_first=True):
        """Send the events of message stores, such as Rest().store, to the bots as they happen.

        Requests must arrive on the loop of the connections. The docs don't say whether an event or the
        response to its request comes first. For a sent message the event came first, 12 to 614 ms earlier
        (30 of 30), and for an edit nearly always (117 of 120). So the HTTP fake waits with its reply until
        the bots have read the events. Other requests were not measured, and are treated the same. For the
        other order hold the event with Plan(hold={'MESSAGE_CREATE'}), and call release() on the wire after
        the reply.

        So a message in the store doesn't mean that the bot's send() has returned. With event_first=False the reply
        doesn't wait. Then either can come first.
        """
        for store in stores:
            store.listeners.append(functools.partial(self.publish, event_first=event_first))

    def publish(self, name, data, *, event_first=False):
        self.gateway.publish(name, data)
        self.send_soon()
        arrivals = ARRIVALS.get()
        if event_first and arrivals is not None:
            arrivals.append(self.arrived)

    async def arrived(self):
        """Wait until the bots have read what was sent so far. A bot that doesn't read delays the reply just a little."""
        reading = [asyncio.ensure_future(wire.seen()) for wire in self.wires if not wire.closed]
        if reading:
            _, late = await asyncio.wait(reading, timeout=0.1)
            for task in late:
                task.cancel()
            await asyncio.gather(*reading, return_exceptions=True)

    def wake(self):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return  # The test drives the gateway without a loop, and flushes later.
        self.send_soon()

    def dispatch(self, name, data):
        """Like Gateway.dispatch, but also send the event. Call it on the loop of the connections."""
        self.gateway.dispatch(name, data)
        self.send_soon()

    def send_soon(self):
        async def send():
            for wire in self.wires:
                try:
                    if not wire.closed:
                        await wire.flush()
                except ConnectionError:
                    pass  # The bot has left. The task that reads from it handles that.
                except Exception as exc:
                    self.errors.append(exc)

        task = asyncio.get_running_loop().create_task(send())
        self.flushes.add(task)
        task.add_done_callback(self.flushes.discard)

    @contextmanager
    def serving(self, client, *, memory=False, shards=1, login=True, voice=()) -> Iterator[SimpleNamespace]:
        """Let a client that the test starts itself, perhaps several times, connect to this server.

        It gets local login responses, and other HTTP calls are errors. With login=False its HTTP calls are left
        alone, so that fakes.http.server() can answer them. voice are fakes.voice.VoiceServer objects on loopback.
        """
        from discord.gateway import DiscordWebSocket

        gw = self.gateway

        async def request(route, **kwargs):
            if route.path == '/users/@me':
                return gw.user
            if route.path in ('/oauth2/applications/@me', '/applications/@me'):
                return payloads.application(gw.user['id'])
            if route.path == '/gateway/bot':
                return dict(url=gw.url, shards=shards, session_start_limit=gw.limit())
            raise AssertionError(route.path)

        connect = client.http.ws_connect
        route = SimpleNamespace(sockets=[], stopping=False)

        async def dial(url, **kwargs):
            target = URL(url)
            for host in voice:
                if host.serves(target.authority):
                    return await host.connect(url, **kwargs)
            if target.with_query(None) == DiscordWebSocket.DEFAULT_GATEWAY.with_query(None):
                target = URL(gw.url).with_query(target.query)
            if target.host != '127.0.0.1':
                raise ValueError('Expected a loopback gateway')
            return await (self.memory if memory else connect)(str(target), **kwargs)

        async def local(url, **kwargs):
            if route.stopping:
                raise asyncio.CancelledError
            socket = await dial(url, **kwargs)
            if route.stopping:
                await socket.close()
                raise asyncio.CancelledError
            route.sockets.append(socket)
            return socket

        http = patch.object(client.http, 'request', request) if login else nullcontext()
        with http, patch.object(client.http, 'ws_connect', local):
            yield route

    @asynccontextmanager
    async def running(
        self, client, *, memory=False, shards=1, expected=(), login=True, voice=(), **options
    ) -> AsyncIterator[asyncio.Task]:
        """Start a real client, and close it at the end. See serving() for memory, shards, login and voice."""
        from discord.gateway import KeepAliveHandler

        gw = self.gateway
        with self.serving(client, memory=memory, shards=shards, login=login, voice=voice) as route:
            sockets = route.sockets
            task = asyncio.create_task(client.start(gw.token, **options))
            owner = asyncio.current_task()
            failure = None

            def check(error):
                nonlocal failure
                if failure is not None:
                    return
                if error is None and gw.violations != list(expected[: len(gw.violations)]):
                    error = AssertionError(f'Unexpected gateway violation {gw.violations[-1]}')
                if error is not None:
                    failure = error
                    if owner is asyncio.current_task():
                        raise error
                    if owner:
                        owner.cancel()

            self.check = check
            primary = False
            try:
                yield task
                if failure:
                    raise failure
                gw.check(*expected)
            except asyncio.CancelledError:
                primary = True
                if failure:
                    if sys.version_info >= (3, 11) and owner:
                        owner.uncancel()
                    raise failure from None
                raise
            except BaseException:
                primary = True
                raise
            finally:
                route.stopping = True
                self.check = None
                for wire in self.wires:
                    wire.check = None
                if voice and not task.done():
                    # client.close() waits for Discord to confirm each leave, so the client must still read then.
                    self.unblock()
                    leaves = [call.disconnect(force=True) for call in client.voice_clients]
                    await asyncio.gather(*leaves, return_exceptions=True)
                if not task.done() and not client.is_closed():
                    task.cancel()
                    # wait_for may own a separate connection task on older Python.
                    await asyncio.sleep(0)
                self.unblock()
                try:
                    try:
                        await client.close()
                    finally:
                        if not task.done():
                            task.cancel()
                        # An interrupted handshake can leave a socket outside client.ws.
                        for socket in sockets:
                            if not socket.closed:
                                await socket.close()
                        (result,) = await asyncio.gather(task, return_exceptions=True)
                        for thread in threading.enumerate():
                            if isinstance(thread, KeepAliveHandler) and getattr(thread.ws, 'socket', None) in sockets:
                                thread.stop()
                        # Client.close caches even a cancelled close task.
                        await client.http.close()
                    if isinstance(result, Exception):
                        raise result
                except BaseException:
                    if not primary:
                        raise

    def unblock(self):
        for w in self.wires:
            w.plan.unblock()
            w.resume()

    def attempt(self, url):
        self.history.append(str(url))
        return self.plans.popleft() if self.plans else self.hosts.get(URL(url).path, Plan())

    async def attach(self, url, plan, socket=None, transport=None):
        wire = Wire(self.gateway.connect(url, first=plan.first), plan, socket, self.wires)
        wire.transport = transport
        self.wires.append(wire)
        wire.check = self.check
        try:
            if plan.hello_gate:
                await plan.hello_gate.wait()
            await wire.flush()
        except BaseException:
            await wire.abort()
            raise
        return wire

    async def memory(self, url=None, **kwargs):
        await asyncio.sleep(0)
        url = url or self.gateway.url
        plan = self.attempt(url)
        if plan.refuse == 0:
            raise ConnectionResetError
        if plan.refuse:
            info = aiohttp.RequestInfo(URL(url), 'GET', CIMultiDictProxy(CIMultiDict()), URL(url))
            raise aiohttp.WSServerHandshakeError(info, (), status=plan.refuse)
        return await self.attach(url, plan)

    async def flush(self):
        for wire in self.wires:
            if not wire.closed:
                await wire.flush()

    async def tick(self):
        self.gateway.tick()
        await self.flush()

    async def watch(self, wire):
        while wire.conn.open:
            # User-controlled clocks advance only when the test calls tick().
            if self.gateway.now not in (time.monotonic, asyncio.get_running_loop().time):
                return
            delay = wire.conn.deadline - self.gateway.now()
            if delay < 0:
                wire.conn.reject(1000, 'heartbeat timeout')
                await wire.flush()
                return
            await asyncio.sleep(delay or time.get_clock_info('monotonic').resolution)

    async def handle(self, request):
        plan = self.attempt(request.url)
        if plan.refuse == 0:
            request.transport.abort()
            return web.Response()
        if plan.refuse:
            return web.Response(status=plan.refuse)
        socket = web.WebSocketResponse(max_msg_size=0, autoclose=False, autoping=False)
        await socket.prepare(request)
        task = asyncio.current_task()
        if task is None:
            raise RuntimeError('Expected a gateway handler task')
        self.tasks.add(task)
        wire = watch = None
        try:
            wire = await self.attach(request.url.with_scheme('ws'), plan, socket, request.transport)
            watch = asyncio.create_task(self.watch(wire))
            while wire.conn.open:
                await wire.unpause()
                msg = await socket.receive()
                if msg.type in (aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY):
                    await wire.send_str(msg.data)
                elif msg.type == aiohttp.WSMsgType.CLOSE:
                    await wire.close(msg.data)
                    break
                elif msg.type == aiohttp.WSMsgType.PING:
                    await socket.pong(msg.data)
                elif msg.type == aiohttp.WSMsgType.PONG:
                    wire.pongs = max(wire.pongs, int(msg.data or 0))
                    wire.changed.set()
                else:
                    break
        except ConnectionError as exc:
            if any(w.failure is exc for w in self.wires):
                self.errors.append(exc)
        except Exception as exc:
            self.errors.append(exc)
        finally:
            self.tasks.discard(task)
            if wire and not wire.closed:
                wire.conn.close(1006, client=True)
                wire.finish(1006, discard=True)
            if watch:
                watch.cancel()
                for result in await asyncio.gather(watch, return_exceptions=True):
                    if isinstance(result, Exception) and (
                        not isinstance(result, ConnectionError) or wire and wire.failure is result
                    ):
                        self.errors.append(result)
        return socket

    async def __aenter__(self):
        app = web.Application()
        app.router.add_get('/gw', self.handle)
        app.router.add_get('/resume', self.handle)
        app.router.add_get('/resume/{tail:.*}', self.handle)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        await web.TCPSite(self.runner, '127.0.0.1', 0).start()
        root = f'ws://127.0.0.1:{self.runner.addresses[0][1]}'
        self.gateway.url = root + '/gw'
        self.gateway.resume_url = root + '/resume'
        return self

    async def __aexit__(self, kind, *args):
        try:
            await self.cleanup(check=kind is None)
        except Exception:
            if kind is None:
                raise

    async def cleanup(self, *, check=True):
        self.unblock()
        tasks = tuple(self.tasks)
        for task in tasks:
            task.cancel()
        for wire in self.wires:
            if not wire.closed:
                await wire.abort()
        flushes = tuple(self.flushes)
        for task in flushes:
            task.cancel()
        await asyncio.gather(*tasks, *flushes, return_exceptions=True)
        if self.runner:
            await self.runner.cleanup()
            self.runner = None
        if check:
            if self.errors:
                raise self.errors.pop(0)
            if self.tasks or any(not w.closed for w in self.wires):
                raise AssertionError('unfinished gateway connection')
            self.gateway.check()
