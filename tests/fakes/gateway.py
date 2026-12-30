"""Discord's main gateway. Rules queue replies synchronously. Both transports drain the same queues."""

from __future__ import annotations

import asyncio
import json
import sys
import time
import zlib
from collections import deque
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from importlib import import_module
from typing import Any, Callable, Optional
from unittest.mock import patch

import aiohttp
from aiohttp import web
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

from fakes import payloads

# Gateway Close Event Codes. 4007 and 4009 allow a new login only.
RECONNECT = {4000, 4001, 4002, 4003, 4005, 4007, 4008, 4009}
FATAL = {4004, 4010, 4011, 4012, 4013, 4014}
RESUMABLE = RECONNECT - {4007, 4009}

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
    """Undocumented choices. See specs/fakes-gateway for alternatives."""

    grace: float = 0
    missed_code: int = 4000
    lifetime: Optional[float] = None
    survive: set = field(default_factory=lambda: RESUMABLE | {1006})
    versions: tuple = (10,)
    invalid_command: int = 4001
    reject_wrong_url: bool = False
    empty_chunk: bool = True
    case_sensitive: bool = False
    large_at_threshold: bool = False
    reset_on_last: bool = True
    rolling: bool = True
    payload_compression: bool = False
    leave_flag: Optional[bool] = None
    startup_order: bool = True
    outage_delete: bool = True
    rate_invalid: bool = False
    invalid_resume: bool = False
    resumed: dict = field(default_factory=dict)
    event_schemas: dict = field(default_factory=dict)
    latest_heartbeat: bool = True
    concurrent_resume: bool = False
    retry_invalid: bool = False
    malformed_resume: Optional[int] = 4001
    outage_code: Optional[int] = None
    strict_since: bool = False
    legacy_game: bool = True
    presence_limit_code: Optional[int] = None
    check_compression: bool = True
    round_allowance: Callable = int
    join_flag: Optional[bool] = None


def require(valid, field):
    if not valid:
        raise ValueError(f'Invalid gateway {field}')


def packet(op, data=None, name=None, seq=None, schemas=None):
    if op == 0:
        require(isinstance(name, str) and type(seq) is int and seq > 0, 'dispatch name or sequence')
        validate_event(name, data, schemas)
    else:
        require(op in (1, 7, 9, 10, 11) and name is None and seq is None, 'control opcode or envelope')
        if op == 10:
            payloads.validate('hello', data)
        elif op == 9:
            require(type(data) is bool, 'invalid session flag')
        else:
            require(data is None, 'control data')
    return dict(op=op, d=data, t=name, s=seq)


def validate_event(name, data, schemas):
    # Core covers the common events. Check the remaining gateway replies here.
    require(isinstance(data, dict), 'dispatch data')
    if schemas and name in schemas:
        schemas[name](data)
        return
    if name == 'RESUMED':
        return
    if name == 'RATE_LIMITED':
        require(type(data['opcode']) is int and data['opcode'] == 8, 'limited opcode')
        require(type(data['retry_after']) is float and data['retry_after'] > 0, 'retry interval')
        require(isinstance(data['meta'], dict) and isinstance(data['meta'].get('nonce', ''), str), 'rate limit metadata')
        data = data['meta']
    elif name in ('GUILD_MEMBER_ADD', 'GUILD_MEMBER_UPDATE', 'GUILD_MEMBER_REMOVE'):
        payloads.validate('user', data['user'])
        if name != 'GUILD_MEMBER_REMOVE':
            member = {k: v for k, v in data.items() if k != 'guild_id'}
            if name == 'GUILD_MEMBER_UPDATE':
                require({'avatar', 'banner', 'roles', 'joined_at'} <= member.keys(), 'member update fields')
                member = dict(dict(flags=0, deaf=False, mute=False), **member)
            payloads.validate('member', member)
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
            payloads.validate('member', m['member'])
            if m['presence'] is not None:
                payloads.validate('presence_update', m['presence'])
    elif name == 'CHANNEL_INFO':
        require(isinstance(data['channels'], list), 'channel list')
        for c in data['channels']:
            require(isinstance(c['id'], str) and snow(c['id']), 'channel id')
            require(c.get('status') is None or isinstance(c['status'], str), 'channel status')
            require(c.get('voice_start_time') is None or type(c['voice_start_time']) is int, 'voice start time')
    elif name == 'SOUNDBOARD_SOUNDS':
        require(
            isinstance(data['soundboard_sounds'], list) and all(isinstance(x, dict) for x in data['soundboard_sounds']),
            'sound list',
        )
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
        }.get(name, name.lower())
        payloads.validate(kind, data)
        return
    require(isinstance(data['guild_id'], str) and snow(data['guild_id']), 'guild id')


def snow(value):
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        value = int(value)
    return type(value) is int and 0 < value < 2**64


def presence(d, strict_since):
    return (
        isinstance(d, dict)
        and type(d.get('afk')) is bool
        and 'since' in d
        and (not strict_since or d['since'] is None or type(d['since']) is int)
        and d.get('status') in ('online', 'offline', 'idle', 'dnd', 'invisible')
        and isinstance(d.get('activities'), list)
        and all(
            isinstance(a, dict) and isinstance(a.get('name'), str) and type(a.get('type')) is int and a['type'] in range(6)
            for a in d['activities']
        )
    )


def prune(times, now, seconds, rolling):
    while times and now >= times[0] + seconds:
        if not rolling:
            times.clear()
            break
        times.popleft()


class Gateway:
    """One application, including its disconnected sessions and shared rate limits."""

    def __init__(
        self,
        now: Callable[[], float],
        guilds=(),
        *,
        token='test',
        bot_id=1,
        privileged=0,
        max_concurrency=1,
        interval=45000,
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
        self.interval = interval
        self.policy: Policy = policy or Policy()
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

    def check(self, *expected):
        if self.violations != list(expected):
            raise AssertionError(self.violations)
        self.violations.clear()

    def limit(self):
        now = self.now()
        prune(self.starts, now, 86400, self.policy.rolling)
        total = 1000 if len(self.guilds) <= 150000 else max(2000, self.policy.round_allowance(len(self.guilds) / 200))
        left = self.starts[0] + 86400 - now if self.starts else 86400
        return dict(
            total=total,
            remaining=max(0, total - len(self.starts)),
            reset_after=round(left * 1000),
            max_concurrency=self.max_concurrency,
        )

    def connect(self, url=None, *, first=10):
        conn = Connection(self, URL(url or self.url))
        self.connections.append(conn)
        self.active.add(conn)
        if conn.version not in self.policy.versions:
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
                c.reject(self.policy.missed_code, 'heartbeat timeout')
        for session in self.sessions.values():
            session.expire(now)

    def dispatch(self, name, data):
        """Route an externally supplied event, including to disconnected sessions."""
        for session in self.sessions.values():
            session.expire(self.now())
            if session.alive:
                session.route(name, data)

    def delete(self, guild_id, *, outage):
        key = str(guild_id)
        data: dict = dict(id=key)
        if outage:
            self.guilds[key] = payloads.unavailable_guild(key)
            data['unavailable'] = True
        else:
            del self.guilds[key]
            if self.policy.leave_flag is not None:
                data['unavailable'] = self.policy.leave_flag
        self.dispatch('GUILD_DELETE', data)

    def join(self, guild):
        data = dict(guild)
        data.pop('unavailable', None)
        if self.policy.join_flag is not None:
            data['unavailable'] = self.policy.join_flag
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
        self.compress = c.compress
        self.threshold = d.get('large_threshold', 50)
        self.intents = d['intents']
        self.presence = d.get('presence')
        self.alive = True
        self.expires: Optional[float] = None
        self.events: list[dict] = []
        self.delivered: set[int] = set()

    def expire(self, now=None):
        """Force expiry, or check a configured deadline at now."""
        if now is None or (self.expires is not None and now >= self.expires):
            if self.connection:
                self.connection.close(4009)
            self.alive = False

    def owns(self, gid):
        return (int(gid) >> 22) % self.count == self.shard if gid is not None else self.shard == 0

    def emit(self, name, data):
        event = packet(0, deepcopy(data), name, len(self.events) + 1, self.gateway.policy.event_schemas)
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
        large = size > self.threshold or (size == self.threshold and self.gateway.policy.large_at_threshold)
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
        states = [{k: v for k, v in state.items() if k != 'guild_id'} for state in g['voice_states']]
        return dict(g, large=large, members=members, presences=presences, voice_states=states)


class Connection:
    """Server end of one WebSocket. An integer in out is a close code."""

    def __init__(self, gateway: Gateway, url):
        self.gateway = gateway
        self.policy = gateway.policy
        self.url = url.with_query(None)
        self.version = next((v for v in gateway.policy.versions if str(v) == url.query.get('v', '10')), None)
        self.encoding = url.query.get('encoding', 'json')
        self.compression = url.query.get('compress')
        self.compress = False
        self.open = True
        self.owed = False
        self.session: Optional[Session] = None
        self.received: list[dict] = []
        self.out: list[Any] = []
        self.times: deque = deque()
        self.status_times: deque = deque()
        self.client_code: Optional[int] = None
        self.invalidated = False
        self.buffered = False
        self.delivered: Optional[int] = None
        self.sent: set[int] = set()
        self.restart_timer()

    def enqueue(self, event):
        self.out.append(deepcopy(event))
        if not self.buffered:
            self.deliver(event)

    def deliver(self, event):
        if event['op'] == 0:
            self.delivered = event['s']
            self.sent.add(event['s'])

    def heartbeat_ok(self, d):
        if self.session:
            if self.policy.latest_heartbeat:
                return d == self.delivered
            return d is None or d in self.sent
        if d is None:
            return True
        # discord.py sends its previous cursor with the first beat before RESUME.
        return any(
            s.alive and not s.connection and self.url == URL(s.resume_url) and d in s.delivered
            for s in self.gateway.sessions.values()
        )

    def data(self, op):
        return [m['d'] for m in self.received if m['op'] == op]

    def restart_timer(self):
        self.deadline = self.gateway.now() + self.gateway.interval / 1000 + self.policy.grace

    def signal(self, op, data=None):
        if not self.open or op not in (1, 7, 9):
            raise ValueError('Expected opcode 1, 7 or 9 on an open connection')
        if op == 1:
            self.owed = True
        if op == 9:
            require(type(data) is bool, 'invalid session flag')
            self.invalidated = not data and not self.policy.retry_invalid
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
            keep = code in self.policy.survive
        if self.session and self.session.connection is self:
            self.session.connection = None
            self.session.alive = keep
            self.session.delivered.update(self.sent)
            if self.policy.lifetime is not None:
                self.session.expires = self.gateway.now() + self.policy.lifetime

    def reject(self, code, reason):
        self.gateway.violations.append(reason)
        self.close(code)

    def invalid(self, reason):
        self.reject(self.policy.invalid_command, reason)

    def receive(self, raw):
        if not self.open:
            raise ConnectionResetError
        if self.gateway.now() > self.deadline:
            return self.reject(self.policy.missed_code, 'heartbeat timeout')
        try:
            if not isinstance(raw, str) or len(raw.encode()) > 4096:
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
        prune(self.times, now, 60, self.policy.rolling)
        if len(self.times) >= 120:
            return self.reject(4008, 'event rate')
        self.times.append(now)
        op, d = obj['op'], obj['d']
        if op == 1:
            if d is not None and (type(d) is not int or d < 0):
                return self.invalid('heartbeat sequence')
            if not self.heartbeat_ok(d):
                self.gateway.violations.append('heartbeat sequence')
            self.restart_timer()
            self.owed = False
            self.out.append(packet(11))
            return
        if op not in (2, 3, 4, 6, 8, 31, 43):
            return self.reject(4001, 'opcode')
        if not isinstance(d, dict):
            return self.invalid('data')
        if self.invalidated:
            return self.reject(4003, 'invalidated')
        if op in (2, 6):
            if self.session:
                return self.reject(4005, 'duplicate login')
            if self.gateway.revoked or d.get('token') != self.gateway.token:
                return self.reject(4004, 'authentication')
            if op == 2:
                return self.identify(d)
            return self.resume(d)
        if not self.session:
            return self.reject(4003, 'unauthenticated')
        if op in (8, 43) and self.outage(d.get('guild_id')):
            return
        if op == 8:
            return self.members(d, self.session)
        if op == 3:
            if not presence(d, self.policy.strict_since):
                return self.invalid('presence')
            prune(self.status_times, now, 20, self.policy.rolling)
            if len(self.status_times) >= 5:
                if self.policy.presence_limit_code is not None:
                    self.reject(self.policy.presence_limit_code, 'presence rate')
                return
            self.status_times.append(now)
            self.session.presence = d
        if op == 4:
            if (
                not snow(d.get('guild_id'))
                or 'channel_id' not in d
                or (d['channel_id'] is not None and not snow(d['channel_id']))
                or any(type(d.get(k)) is not bool for k in ('self_deaf', 'self_mute'))
            ):
                return self.invalid('voice')
            if self.gateway.voice:
                for name, body in self.gateway.voice(d):
                    self.gateway.dispatch(name, body)
        if op == 31:
            ids = d.get('guild_ids')
            if not isinstance(ids, list) or not all(snow(i) for i in ids):
                return self.invalid('soundboard')
            for gid in ids:
                if self.outage(gid):
                    if not self.open:
                        break
                    continue
                g = self.gateway.guilds.get(str(gid))
                if g and self.session.owns(gid):
                    self.session.emit('SOUNDBOARD_SOUNDS', dict(guild_id=str(gid), soundboard_sounds=g['soundboard_sounds']))
        if op == 43:
            fields = d.get('fields')
            if (
                not snow(d.get('guild_id'))
                or not isinstance(fields, list)
                or not all(f in ('status', 'voice_start_time') for f in fields)
            ):
                return self.invalid('channel info')
            g = self.gateway.guilds.get(str(d['guild_id']))
            if g and self.session.owns(g['id']):
                channels = [dict(id=c['id'], **{f: c.get(f) for f in fields}) for c in g['channels']]
                self.session.emit('CHANNEL_INFO', dict(guild_id=g['id'], channels=channels))

    def outage(self, gid):
        if not self.gateway.guilds.get(str(gid), {}).get('unavailable'):
            return False
        if self.policy.outage_code is not None:
            self.close(self.policy.outage_code)
        return True

    def identify(self, d):
        props = d.get('properties')
        activity = d.get('presence')
        if self.policy.legacy_game and isinstance(activity, dict) and 'game' in activity and 'activities' not in activity:
            game = activity['game']
            if game is None:
                activity = {'since': None, 'afk': False, **activity}
            d = dict(d, presence=dict(activity, activities=[] if game is None else [game]))
        threshold = d.get('large_threshold', 50)
        if (
            not isinstance(props, dict)
            or not all(isinstance(props.get(k, props.get('$' + k)), str) for k in ('os', 'browser', 'device'))
            or type(threshold) is not int
            or not 50 <= threshold <= 250
            or type(d.get('compress', False)) is not bool
            or type(d.get('capabilities', 0)) is not int
            or ('presence' in d and not presence(d['presence'], self.policy.strict_since))
        ):
            return self.invalid('identify fields')
        gw = self.gateway
        intents = d.get('intents')
        if type(intents) is not int or intents & ~VALID:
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
        if limit['remaining'] <= int(self.policy.reset_on_last):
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
            return self.signal(9, self.policy.rate_invalid)
        previous = shard // gw.max_concurrency * gw.max_concurrency
        if (
            self.policy.startup_order
            and previous
            and sum(1 for i, n in gw.started if n == count and i < previous) < previous
        ):
            gw.violations.append('shard order')
        gw.buckets[key] = now
        gw.started.add((shard, count))
        self.compress = d.get('compress', False) and not self.compression and self.policy.payload_compression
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
        for g in guilds:
            if g.get('unavailable') and self.policy.outage_delete:
                session.route('GUILD_DELETE', payloads.unavailable_guild(g['id']))
            else:
                session.route('GUILD_CREATE', g if not g.get('unavailable') else payloads.unavailable_guild(g['id']))

    def resume(self, d):
        sid, seq = d.get('session_id'), d.get('seq')
        if not isinstance(sid, str) or type(seq) is not int:
            if self.policy.malformed_resume is None:
                self.gateway.violations.append('resume fields')
                if isinstance(sid, str) and sid in self.gateway.sessions:
                    self.gateway.sessions[sid].expire()
                return self.signal(9, False)
            return self.reject(self.policy.malformed_resume, 'resume fields')
        session = self.gateway.sessions.get(sid)
        if session:
            session.expire(self.gateway.now())
        if not session or not session.alive:
            return self.signal(9, self.policy.invalid_resume)
        if session.connection and not self.policy.concurrent_resume:
            return self.signal(9, True)
        if self.url != URL(session.resume_url):
            self.gateway.violations.append('resume URL')
            if self.policy.reject_wrong_url:
                session.expire()
                return self.signal(9, False)
        if (session.version, session.encoding) != (self.version, self.encoding):
            return self.reject(4012, 'resume parameters')
        if session.compression != self.compression and self.policy.check_compression:
            self.gateway.violations.append('resume compression')
        if not 1 <= seq <= len(session.events):
            if not session.connection:
                session.expire()
            return self.reject(4007, 'resume sequence')
        if session.connection:
            previous = session.connection
            session.delivered.update(previous.sent)
            session.connection = None
            previous.close(4000)
        self.session = session
        self.compress = session.compress and not self.compression
        self.delivered = seq
        self.sent.add(seq)
        session.connection = self
        session.expires = None
        for event in session.events[seq:]:
            self.enqueue(event)
        session.emit('RESUMED', self.policy.resumed)

    def members(self, d, session):
        gid = str(d.get('guild_id'))
        g = self.gateway.guilds.get(gid)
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
        found = g['members']
        if 'query' in d:
            q, limit = d['query'], d.get('limit')
            if not isinstance(q, str) or type(limit) is not int or limit < 0:
                return self.invalid('member query')
            if not q and not session.intents & 2:
                return self.invalid('members intent')
            if not q and not limit:
                now = self.gateway.now()
                until = self.gateway.requests.get(gid, now)
                if until > now:
                    session.emit('RATE_LIMITED', dict(opcode=8, retry_after=float(until - now), meta=meta))
                    return
                self.gateway.requests[gid] = now + 30
            else:
                normalize = str if self.policy.case_sensitive else str.casefold
                found = [m for m in found if normalize(m['user']['username']).startswith(normalize(q))]
                found = found[: min(limit, 100) if q else limit]
        else:
            ids = d['user_ids']
            if not isinstance(ids, list):
                ids = [ids]
            if not all(snow(i) for i in ids):
                return self.invalid('user ids')
            lookup = {m['user']['id']: m for m in found}
            keys = list(dict.fromkeys(map(str, ids)))
            found = [lookup[i] for i in keys if i in lookup][:100]
            missing = [i for i in keys if i not in lookup]
            if missing:
                meta['not_found'] = missing
        count = max(int(self.policy.empty_chunk), (len(found) + 999) // 1000)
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
    """One connection attempt. Select replies by event name, or by control opcode."""

    refuse: Optional[int] = None
    first: Optional[int] = 10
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

    def unblock(self):
        for gate in (self.hello_gate, self.pause_gate, self.close_gate):
            if gate:
                gate.set()


class Wire:
    """Shared delivery and fault injection. A held packet hasn't entered the compressor yet."""

    def __init__(self, conn: Connection, plan: Plan, socket=None):
        self.conn = conn
        conn.buffered = True
        self.failure: Optional[Exception] = None
        self.plan = plan
        self.socket = socket
        self.transport: Any = None
        self.held: list[dict] = []
        self.messages: asyncio.Queue = asyncio.Queue()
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
        self.close_code = code
        self.held.clear()
        self.plan.unblock()
        if discard:
            while not self.messages.empty():
                self.messages.get_nowait()
        if self.socket is None:
            if code != 1006 and not discard:
                self.messages.put_nowait(aiohttp.WSMessage(aiohttp.WSMsgType.CLOSE, code, ''))
            self.messages.put_nowait(aiohttp.WSMessage(aiohttp.WSMsgType.CLOSED, None, ''))

    async def flush(self):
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
                                self.failure = exc
                                raise
                        self.finish(item)
                        if self.socket is not None:
                            if item == 1006:
                                self.transport.abort()
                            else:
                                await self.socket.close(code=item)
                        return
                    key = item['t'] or item['op']
                    if key == 10 and self.plan.hello_gate:
                        await self.plan.hello_gate.wait()
                        if self.closed:
                            return
                        self.conn.restart_timer()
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
        raw = json.dumps(item, separators=(',', ':'))
        if self.encoder:
            data = self.encoder.compress(raw.encode()) + self.encoder.flush(self.mode)
        elif self.conn.compress and item['op'] == 0:
            data = zlib.compress(raw.encode())
        else:
            data = raw
        if self.socket is None:
            kind = aiohttp.WSMsgType.TEXT if isinstance(data, str) else aiohttp.WSMsgType.BINARY
            self.messages.put_nowait(aiohttp.WSMessage(kind, data, ''))
        elif isinstance(data, str):
            await self.socket.send_str(data)
        else:
            await self.socket.send_bytes(data)
        self.conn.deliver(item)

    async def unpause(self):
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
            self.conn.receive(data)
            if self.plan.reset_on is not None and self.conn.received and self.conn.received[-1]['op'] == self.plan.reset_on:
                return await self.abort()
            if self.plan.intercept:
                await self.plan.intercept(self)
        except Exception as exc:
            self.failure = exc
            raise
        await self.flush()

    async def receive(self, timeout=None):
        if self.messages.empty():
            if self.closed:
                return aiohttp.WSMessage(aiohttp.WSMsgType.CLOSED, None, '')
            item = await self.messages.get() if timeout is None else await asyncio.wait_for(self.messages.get(), timeout)
        else:
            item = self.messages.get_nowait()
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
            self.conn.out.clear()
            self.conn.close(1006, client=True)
            self.finish(1006, discard=True)
            if self.transport:
                self.transport.abort()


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
        self.runner: Optional[web.AppRunner] = None

    @asynccontextmanager
    async def running(self, client, *, memory=False, shards=1, **options):
        """Start a real client using local login responses. Other HTTP calls are errors."""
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

        async def local(url, **kwargs):
            target = URL(url)
            if target.with_query(None) == DiscordWebSocket.DEFAULT_GATEWAY.with_query(None):
                target = URL(gw.url).with_query(target.query)
            if target.host != '127.0.0.1':
                raise ValueError('Expected a loopback gateway')
            return await (self.memory if memory else connect)(str(target), **kwargs)

        http = patch.object(client.http, 'request', request)
        with http, patch.object(client.http, 'ws_connect', local):
            task = asyncio.create_task(client.start(gw.token, **options))
            primary = False
            try:
                yield task
            except BaseException:
                primary = True
                raise
            finally:
                self.unblock()
                try:
                    try:
                        await client.close()
                    finally:
                        if not task.done():
                            task.cancel()
                        (result,) = await asyncio.gather(task, return_exceptions=True)
                    if isinstance(result, Exception):
                        raise result
                    session = getattr(client.http, '_HTTPClient__session', None)
                    if session and not session.closed:
                        raise AssertionError('HTTP session still open')
                except Exception:
                    if not primary:
                        raise

    def unblock(self):
        for w in self.wires:
            w.plan.unblock()

    def attempt(self, url):
        self.history.append(str(url))
        return self.plans.popleft() if self.plans else self.hosts.get(URL(url).path, Plan())

    async def attach(self, url, plan, socket=None, transport=None):
        wire = Wire(self.gateway.connect(url, first=plan.first), plan, socket)
        wire.transport = transport
        self.wires.append(wire)
        await wire.flush()
        return wire

    async def memory(self, url=None, **kwargs):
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
                wire.conn.reject(self.gateway.policy.missed_code, 'heartbeat timeout')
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
        socket = web.WebSocketResponse(max_msg_size=0, autoclose=False)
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
                else:
                    break
        except ConnectionError as exc:
            if any(w.failure is exc for w in self.wires):
                self.errors.append(exc)
        except Exception as exc:
            self.errors.append(exc)
        finally:
            self.tasks.discard(task)
            if wire:
                wire.conn.close(1006, client=True)
                if not wire.closed:
                    wire.finish(1006, discard=True)
            if watch:
                watch.cancel()
                for result in await asyncio.gather(watch, return_exceptions=True):
                    if isinstance(result, Exception) and not isinstance(result, ConnectionError):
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
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.runner:
            await self.runner.cleanup()
            self.runner = None
        if check:
            if self.errors:
                raise self.errors.pop(0)
            if self.tasks or any(not w.closed for w in self.wires):
                raise AssertionError('unfinished gateway connection')
            self.gateway.check()
