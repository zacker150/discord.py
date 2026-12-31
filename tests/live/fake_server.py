"""A small Discord on 127.0.0.1 for the tests of this program: HTTP, gateway, voice servers and one test server.

It knows what the scenarios need. The rate limits and the signed messages of encrypted calls come from `tests/fakes`. The rest
doesn't, because those fakes stand for one bot each: here two bots with tokens of their own share a server, and what one does
over HTTP or voice reaches the other one's gateway.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import datetime
import json
import struct
import sys
import time
import zlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import aiohttp
from aiohttp import web

import discord
from discord.gateway import DiscordWebSocket
from discord.http import Route

SERVER, OWNER, SOMEBODY, STRANGER_SERVER = (
    '900000000000000001',
    '100000000000000001',
    '100000000000000002',
    '900000000000000009',
)
BOTS = {'bot-a': '200000000000000001', 'bot-b': '200000000000000002'}
TOKENS = {
    'bot-a': 'MjAwMDAwMDAwMDAwMDAwMDAx.GaaaaA.fake-token-of-the-first-bot-000000000a',
    'bot-b': 'MjAwMDAwMDAwMDAwMDAwMDAy.GbbbbB.fake-token-of-the-second-bot-00000000b',
}
MODE, KEY = 'aead_xchacha20_poly1305_rtpsize', bytes(range(32))

sys.path.append(str(Path(__file__).parents[1]))
from fakes.http import Bucket, Limits  # noqa: E402 - only now it can be found

try:
    from fakes.voice_peer import Mls, vec
except ImportError:  # davey is missing, so there are no encrypted calls
    Mls = vec = None  # type: ignore


def user(id: str) -> Dict[str, Any]:
    name = {OWNER: 'the owner', SOMEBODY: 'somebody'}.get(id, 'bot')
    return {
        'id': id,
        'username': name,
        'discriminator': '0',
        'avatar': None,
        'global_name': None,
        'bot': id in BOTS.values(),
    }


class Session:
    """What Discord remembers of a login."""

    def __init__(self, id: str, name: str, shard: List[int], intents: int) -> None:
        self.id, self.name, self.shard, self.intents = id, name, shard, intents
        self.alive = True
        self.socket: Any = None
        self.events: List[Dict[str, Any]] = []


def limits() -> Limits:
    """The measured ones, and those for pins, which the shared fake leaves to its user."""
    limits = Limits.measured()
    for name, method in (('pin', 'PUT'), ('unpin', 'DELETE')):
        limits.bind(Bucket(name, 5, 1), (method, r'/channels/\d+/(?:messages/)?pins/\d+'))
    return limits


class Compressor:
    """Discord's transport compression."""

    def __init__(self, kind: Optional[str]) -> None:
        self.kind = kind
        if kind == 'zlib-stream':
            self._zlib = zlib.compressobj()
        elif kind == 'zstd-stream':
            from compression import zstd  # Python 3.14

            self._zstd, self._flush = zstd.ZstdCompressor(), zstd.ZstdCompressor.FLUSH_BLOCK

    def __call__(self, text: str) -> Any:
        if self.kind == 'zlib-stream':
            return self._zlib.compress(text.encode()) + self._zlib.flush(zlib.Z_SYNC_FLUSH)
        if self.kind == 'zstd-stream':
            return self._zstd.compress(text.encode(), self._flush)
        return text


class Participant(asyncio.DatagramProtocol):
    """One voice connection: the websocket and the UDP socket of the server."""

    def __init__(self, room: Room, name: str, socket: Any, ssrc: int) -> None:
        self.room, self.name, self.socket, self.ssrc = room, name, socket, ssrc
        self.id = BOTS[name]
        self.address: Any = None
        self.key_package: Optional[bytes] = None
        self.sequence = 0
        self.ready: Dict[int, asyncio.Event] = collections.defaultdict(asyncio.Event)
        self.wanted = asyncio.Event()  # it has sent a key package that isn't used yet

    def connection_made(self, transport: Any) -> None:
        self.udp = transport

    def datagram_received(self, data: bytes, addr: Any) -> None:
        self.address = addr
        if data[1] == 1:  # IP discovery
            reply = bytearray(74)
            reply[1] = 2
            reply[8:17] = b'127.0.0.1'
            reply[-2:] = struct.pack('>H', addr[1])
            return self.udp.sendto(bytes(reply), addr)
        for other in self.room.people:
            if other is not self and other.address is not None:
                other.udp.sendto(data, other.address)

    async def send(self, op: int, data: Any) -> None:
        self.sequence += 1
        with contextlib.suppress(ConnectionError, RuntimeError):
            if isinstance(data, bytes):
                await self.socket.send_bytes(struct.pack('>HB', self.sequence, op) + data)
            else:
                await self.socket.send_str(json.dumps({'op': op, 'seq': self.sequence, 'd': data}))


class Room:
    """The call in one voice channel, with its encrypted group."""

    def __init__(self, channel: str, encrypted: bool) -> None:
        self.people: List[Participant] = []
        self.encrypted = encrypted
        self.mls = Mls(int(channel)) if self.encrypted else None
        self.epoch = 0
        self.transition = 0
        self.leaves: List[Optional[Participant]] = []
        self.changes: asyncio.Queue[Any] = asyncio.Queue()
        self.commits: asyncio.Queue[bytes] = asyncio.Queue()

    async def follow(self) -> None:
        """Keep the group in step with the people. One change at a time."""
        while True:
            person, joins = await self.changes.get()
            others = [other for other in self.leaves if other is not None and other is not person and other in self.people]
            if joins and person not in self.people:
                continue
            if not others:
                # The group of somebody who is alone has not begun yet
                self.leaves, self.epoch = [person if joins else None], 0
                continue
            proposals = []
            if person in self.leaves:
                proposals.append(self.mls.remove(self.epoch, self.leaves.index(person)))
                self.leaves[self.leaves.index(person)] = None
            if joins:
                proposals.append(self.mls.add(self.epoch, person.key_package))
                if None not in self.leaves:
                    self.leaves.append(None)
                self.leaves[self.leaves.index(None)] = person
            if not proposals:
                continue
            for other in others:
                await other.send(27, b'\x00' + vec(b''.join(proposals)))
            try:
                frame = await asyncio.wait_for(self.commits.get(), 5)
            except asyncio.TimeoutError:
                continue  # They are gone too
            split = welcome_at(frame)
            self.epoch += 1
            self.transition += 1
            number = struct.pack('>H', self.transition)
            for other in others:
                await other.send(29, number + frame[:split])
            members = list(others)
            if joins:
                await person.send(30, number + frame[split:])
                members.append(person)
            with contextlib.suppress(asyncio.TimeoutError):
                for member in members:
                    await asyncio.wait_for(member.ready[self.transition].wait(), 2)
            for member in members:
                await member.send(22, {'transition_id': self.transition})


def welcome_at(frame: bytes) -> int:
    """Where the welcome begins that follows a commit."""

    def skip(at: int) -> int:
        size = 1 << (frame[at] >> 6)
        return at + size + (int.from_bytes(frame[at : at + size], 'big') & ((1 << (8 * size - 2)) - 1))

    for start in range(len(frame) - 4):
        if frame[start : start + 2] == b'\x00\x02':  # the cipher suite
            with contextlib.suppress(IndexError):
                if skip(skip(start + 2)) == len(frame):
                    return start
    return len(frame)


class FakeDiscord:
    """Use it with `async with`. The attributes in capitals can be changed by a test."""

    def __init__(self) -> None:
        self.STATE_FIRST = True
        self.ENCRYPTED = Mls is not None  # the calls
        self.CHUNK_SECONDS = 5.0  # between two requests for all members
        self.LOGINS_LEFT = 990
        self.PERMISSIONS = str(1 << 3)
        self.REPLY = {}  # (method, beginning of the path) -> (status, body), instead of the real reply
        self.OVERTAKEN = ''  # the first message with this text arrives after the next one in its channel
        self._posted: Dict[str, asyncio.Event] = collections.defaultdict(asyncio.Event)
        self.OTHER_SERVERS: List[str] = []  # large ones, where the bots are too
        self.CLICKS = False  # a person uses what the interactive scenario posts
        self.requests: List[str] = []
        self.asked: List[str] = []  # the server of each request for members
        self.channels: Dict[str, Dict[str, Any]] = {'300000000000000001': self._channel('300000000000000001', 'general', 0)}
        self.messages: Dict[str, Dict[str, Any]] = {}
        self.commands: Dict[str, List[Dict[str, Any]]] = collections.defaultdict(list)
        self.sessions: List[Session] = []
        self.identifies: List[float] = []
        self._ids = 400_000_000_000_000_000
        self._limits = limits()
        self._hooks: Dict[str, Dict[str, Any]] = {}
        self._voice: Dict[str, Optional[str]] = {}  # user -> channel
        self._voice_tokens: Dict[str, Any] = {}
        self._rooms: Dict[str, Room] = {}
        self._chunked: Dict[str, float] = {}
        self._interactions: Dict[str, Dict[str, Any]] = {}
        self._tasks: List[asyncio.Task[Any]] = []

    async def __aenter__(self) -> FakeDiscord:
        app = web.Application(middlewares=[self._api])
        app.router.add_get('/gateway/', self._gateway)
        app.router.add_get('/resume/', self._gateway)
        app.router.add_get('/', self._voice_server)
        self._runner = web.AppRunner(app, shutdown_timeout=0.2, access_log=None)
        await self._runner.setup()
        await web.TCPSite(self._runner, '127.0.0.1', 0).start()
        self.host = f'127.0.0.1:{self._runner.addresses[0][1]}'
        self._old = Route.BASE, DiscordWebSocket.DEFAULT_GATEWAY
        Route.BASE = f'http://{self.host}/api'
        DiscordWebSocket.DEFAULT_GATEWAY = type(self._old[1])(f'ws://{self.host}/gateway/')
        return self

    async def __aexit__(self, *_: Any) -> None:
        Route.BASE, DiscordWebSocket.DEFAULT_GATEWAY = self._old
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        await self._runner.cleanup()

    def id(self) -> str:
        self._ids += 1
        return str(discord.utils.time_snowflake(discord.utils.utcnow()) + self._ids % 4096)

    def later(self, coro: Any) -> None:
        self._tasks.append(asyncio.ensure_future(coro))

    # What there is

    def _channel(self, id: str, name: str, type: int, parent: Optional[str] = None) -> Dict[str, Any]:
        channel = {'id': id, 'guild_id': SERVER, 'name': name, 'type': type, 'position': 0, 'parent_id': parent}
        return {**channel, 'permission_overwrites': [], 'nsfw': False, 'bitrate': 64000, 'user_limit': 0}

    def member(self, id: str) -> Dict[str, Any]:
        roles = ['500000000000000001'] if id in BOTS.values() else []
        return {'user': user(id), 'roles': roles, 'joined_at': None, 'deaf': False, 'mute': False, 'flags': 0}

    @property
    def members(self) -> List[Dict[str, Any]]:
        return [self.member(id) for id in (OWNER, SOMEBODY, *BOTS.values())]

    def server(self) -> Dict[str, Any]:
        def role(id: str, permissions: str) -> Dict[str, Any]:
            role = {'id': id, 'name': 'role', 'position': 0, 'permissions': permissions, 'color': 0, 'hoist': False}
            return {**role, 'colors': {'primary_color': 0}, 'managed': False, 'mentionable': False, 'flags': 0}

        keys = (
            'verification_level default_message_notifications explicit_content_filter mfa_level premium_tier nsfw_level '
            'system_channel_flags afk_timeout'
        )
        lists = 'emojis stickers features presences threads stage_instances guild_scheduled_events soundboard_sounds'
        return {
            **{key: 0 for key in keys.split()},
            **{key: [] for key in lists.split()},
            'id': SERVER,
            'name': 'the test server',
            'member_count': len(self.members),
            'owner_id': OWNER,
            'roles': [role(SERVER, '0'), role('500000000000000001', self.PERMISSIONS)],
            'channels': list(self.channels.values()),
            'voice_states': [self._voice_state(id, channel) for id, channel in self._voice.items() if channel],
            'preferred_locale': 'en-US',
            'large': False,
        }

    def _voice_state(self, id: str, channel: Optional[str]) -> Dict[str, Any]:
        state = {'user_id': id, 'channel_id': channel, 'guild_id': SERVER, 'session_id': f'voice-session-{id}'}
        flags = ('deaf', 'mute', 'self_deaf', 'self_mute', 'self_video', 'suppress')
        return {**state, 'member': self.member(id), **{flag: False for flag in flags}}

    # The gateway

    async def dispatch(self, event: str, data: Any, *, only: Optional[str] = None) -> None:
        """An event happens. Sessions without a connection get it when they resume."""
        for session in list(self.sessions):
            shard, count = session.shard
            if session.alive and (only is None or session.name == only) and (int(SERVER) >> 22) % count == shard:
                await self._send(session, event, data)

    async def _send(self, session: Session, event: str, data: Any) -> None:
        session.events.append({'op': 0, 't': event, 's': len(session.events) + 1, 'd': data})
        if session.socket is not None:
            with contextlib.suppress(ConnectionError, RuntimeError):
                await self._write(session.socket, session.events[-1])

    async def _write(self, socket: Any, payload: Dict[str, Any]) -> None:
        async with socket.lock:
            data = socket.shrink(json.dumps({'s': None, 't': None, **payload}))
            if isinstance(data, str) and socket.small:
                data = zlib.compress(data.encode())
            await (socket.send_str(data) if isinstance(data, str) else socket.send_bytes(data))

    async def _gateway(self, request: web.Request) -> web.StreamResponse:
        socket: Any = web.WebSocketResponse()
        await socket.prepare(request)
        socket.lock = asyncio.Lock()
        socket.shrink, socket.small = Compressor(request.query.get('compress')), False
        session: Optional[Session] = None
        await self._write(socket, {'op': 10, 'd': {'heartbeat_interval': 41250}})
        code = None
        while True:
            message = await socket.receive()
            if message.type is not aiohttp.WSMsgType.TEXT:
                code = message.data if message.type is aiohttp.WSMsgType.CLOSE else None
                break
            payload = json.loads(message.data)
            op, data = payload['op'], payload['d']
            if op == 1:
                await self._write(socket, {'op': 11, 'd': None})
            elif op == 2:
                session = await self._identify(socket, data)
            elif op == 6:
                session = await self._resume(socket, data)
            elif op == 4 and session is not None:
                self.later(self.move(session.name, data['channel_id'] and str(data['channel_id'])))
            elif op == 8 and session is not None:
                await self._request_members(session, data)
        if session is not None and session.socket is socket:
            session.socket = None
            session.alive = code not in (1000, 1001)
        return socket

    async def _identify(self, socket: Any, data: Dict[str, Any]) -> Session:
        name = next(name for name, token in TOKENS.items() if token == data['token'])
        self.identifies.append(time.monotonic())
        session = Session(f'{len(self.sessions):032x}', name, data.get('shard', [0, 1]), data['intents'])
        self.sessions.append(session)
        session.socket = socket
        socket.small = bool(data.get('compress')) and socket.shrink.kind is None
        mine = (int(SERVER) >> 22) % session.shard[1] == session.shard[0]
        ready = {
            'v': 10,
            'user': user(BOTS[name]),
            'guilds': [{'id': id, 'unavailable': True} for id in ([SERVER] if mine else []) + self.OTHER_SERVERS],
            'session_id': session.id,
            'resume_gateway_url': f'ws://{self.host}/resume/',
            'application': {'id': BOTS[name], 'flags': 0},
            'shard': session.shard,
        }
        await self._send(session, 'READY', ready)
        if mine and session.intents & 1:
            # Without the intent for presences, Discord sends only the bot itself
            members = self.members if session.intents & (1 << 8) else [self.member(BOTS[name])]
            await self._send(session, 'GUILD_CREATE', {**self.server(), 'members': members})
            for id in self.OTHER_SERVERS:
                other = {**self.server(), 'id': id, 'channels': [], 'voice_states': [], 'large': True, 'member_count': 1000}
                await self._send(session, 'GUILD_CREATE', {**other, 'members': [self.member(BOTS[name])]})
        return session

    async def _resume(self, socket: Any, data: Dict[str, Any]) -> Optional[Session]:
        session = next((s for s in self.sessions if s.id == data['session_id'] and s.alive), None)
        if session is None or data['seq'] > len(session.events):
            # A wrong number doesn't end the session. The right one still works afterwards
            await self._write(socket, {'op': 9, 'd': False})
            return None
        missed = session.events[data['seq'] :]
        session.socket = socket
        for event in missed:
            await self._write(socket, event)
        await self._send(session, 'RESUMED', {})
        return session

    async def _request_members(self, session: Session, data: Dict[str, Any]) -> None:
        nonce, wanted = data.get('nonce'), data.get('user_ids')
        self.asked.append(str(data['guild_id']))
        if self.asked[-1] != SERVER:
            return
        if not wanted:
            wait = self._chunked.get(session.name, 0.0) + self.CHUNK_SECONDS - time.monotonic()
            if wait > 0:
                limited = {'opcode': 8, 'retry_after': wait, 'meta': {'guild_id': SERVER, 'nonce': nonce}}
                return await self._send(session, 'RATE_LIMITED', limited)
            self._chunked[session.name] = time.monotonic()
        members = [m for m in self.members if not wanted or m['user']['id'] in map(str, wanted)]
        chunk = {'guild_id': SERVER, 'members': members, 'chunk_index': 0, 'chunk_count': 1, 'nonce': nonce}
        await self._send(session, 'GUILD_MEMBERS_CHUNK', chunk)

    # Voice

    async def move(self, name: str, channel: Optional[str]) -> None:
        """A bot joins, moves, leaves, or is moved."""
        id, before = BOTS[name], self._voice.get(BOTS[name])
        if channel is None and before is None:
            return
        self._voice[id] = channel
        if channel != before:
            code = 4014 if before in self._voice.values() else 4022  # whether somebody stays there
            for room in list(self._rooms.values()):
                for person in [person for person in room.people if person.name == name]:
                    self.later(person.socket.close(code=code))
        state = self.dispatch('VOICE_STATE_UPDATE', self._voice_state(id, channel))
        if channel is None or channel == before:
            return await state
        token = f'voice-token-{len(self._voice_tokens)}'
        self._voice_tokens[token] = name, channel
        server = {'token': token, 'guild_id': SERVER, 'endpoint': self.host}
        events = [state, self.dispatch('VOICE_SERVER_UPDATE', server, only=name)]
        for event in events if self.STATE_FIRST else reversed(events):
            await event

    async def _voice_server(self, request: web.Request) -> web.StreamResponse:
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        await socket.send_str(json.dumps({'op': 8, 'd': {'heartbeat_interval': 41250}}))
        person: Optional[Participant] = None
        room: Any = None
        try:
            async for message in socket:
                if message.type is aiohttp.WSMsgType.BINARY:
                    op, data = message.data[0], message.data[1:]
                else:
                    payload = json.loads(message.data)
                    op, data = payload['op'], payload['d']
                if op == 0:
                    name, channel = self._voice_tokens[data['token']]
                    if self._voice.get(BOTS[name]) != channel:
                        await socket.close(code=4006)
                        break
                    room = self._rooms[channel]
                    person = Participant(room, name, socket, 1000 + len(self._voice_tokens))
                    loop = asyncio.get_running_loop()
                    await loop.create_datagram_endpoint(lambda: person, local_addr=('127.0.0.1', 0))  # type: ignore
                    port = person.udp.get_extra_info('sockname')[1]
                    await person.send(2, {'ssrc': person.ssrc, 'ip': '127.0.0.1', 'port': port, 'modes': [MODE]})
                elif person is None:
                    continue
                elif op == 3:
                    await person.send(6, data)
                elif op == 1:
                    await self._join(room, person)
                elif op == 26:
                    person.key_package = data
                    room.changes.put_nowait((person, True))
                elif op == 28:
                    room.commits.put_nowait(data)
                elif op == 23:
                    person.ready[data['transition_id']].set()
        finally:
            if person is not None:
                person.udp.abort()
                if person in room.people:
                    room.people.remove(person)
                    if room.encrypted:
                        room.changes.put_nowait((person, False))
                    for other in room.people:
                        await other.send(13, {'user_id': person.id})
        return socket

    async def _join(self, room: Room, person: Participant) -> None:
        others = list(room.people)
        room.people.append(person)
        await person.send(4, {'mode': MODE, 'secret_key': list(KEY), 'dave_protocol_version': int(room.encrypted)})
        if room.encrypted:
            await person.send(25, room.mls.sender)
        if others:
            await person.send(11, {'user_ids': [other.id for other in others]})
        for other in others:
            await other.send(11, {'user_ids': [person.id]})

    # The HTTP API

    @web.middleware
    async def _api(self, request: web.Request, handler: Any) -> web.StreamResponse:
        if not request.path.startswith('/api/'):
            return await handler(request)
        path = request.path[len('/api') :]
        self.requests.append(f'{request.method} {path}')
        for (method, start), (status, body) in self.REPLY.items():
            if request.method == method and path.startswith(start):
                return self._json(body, status, {})
        name = next((name for name, token in TOKENS.items() if request.headers.get('Authorization') == f'Bot {token}'), None)
        parts = path.strip('/').split('/')
        now = SimpleNamespace(at=time.time(), ip=request.remote, method=request.method, path=path)
        status, headers, refusal = self._limits.check(now, parts[0] == 'interactions', name)
        if status:
            return self._json(refusal, status, headers)
        if name is None and parts[0] not in ('webhooks', 'interactions'):
            return self._json({'message': '401: Unauthorized', 'code': 0}, 401, headers)
        body: Any = None
        if request.can_read_body:
            if request.content_type == 'multipart/form-data':
                body = json.loads((await request.post())['payload_json'])  # type: ignore
            else:
                body = await request.json()
        try:
            data = await getattr(self, f'api_{parts[0]}')(name or '', request, parts[1:], body)
        except KeyError:
            return self._json({'message': 'Unknown', 'code': 10003}, 404, headers)
        except Refusal as exc:
            return self._json({'message': 'Refused', 'code': exc.code}, 400, headers)
        return web.Response(status=204, headers=headers) if data is None else self._json(data, 200, headers)

    def _json(self, data: Any, status: int, headers: Dict[str, str]) -> web.Response:
        # The library compares the whole header, so there can't be a charset
        return web.Response(body=json.dumps(data).encode(), status=status, content_type='application/json', headers=headers)

    async def api_users(self, name: str, request: Any, parts: List[str], body: Any) -> Any:
        return user(BOTS[name])

    async def api_oauth2(self, name: str, request: Any, parts: List[str], body: Any) -> Any:
        return await self.api_applications(name, request, ['@me'], body)

    async def api_applications(self, name: str, request: Any, parts: List[str], body: Any) -> Any:
        if parts == ['@me']:
            keys = {
                'id': BOTS[name],
                'name': 'application',
                'description': '',
                'icon': None,
                'summary': '',
                'verify_key': '',
            }
            flags = 1 << 13 | 1 << 15 | 1 << 19
            return {**keys, 'flags': flags, 'bot_public': True, 'bot_require_code_grant': False, 'owner': user(OWNER)}
        commands = self.commands[name]
        if request.method == 'PUT':
            commands[:] = [
                {'default_member_permissions': None, **command, 'id': self.id(), 'application_id': parts[0], 'version': '1'}
                for command in body
            ]
        elif request.method == 'DELETE':
            commands[:] = [command for command in commands if command['id'] != parts[-1]]
            return None
        return commands

    async def api_gateway(self, name: str, request: Any, parts: List[str], body: Any) -> Any:
        limit = {'total': 1000, 'remaining': self.LOGINS_LEFT, 'reset_after': 3_600_000, 'max_concurrency': 1}
        return {'url': f'ws://{self.host}/gateway/', 'shards': 1, 'session_start_limit': limit}

    async def api_guilds(self, name: str, request: Any, parts: List[str], body: Any) -> Any:
        if parts[0] != SERVER:
            raise KeyError(parts[0])
        if len(parts) == 1:
            return self.server()
        if parts[1] == 'channels':
            channel = {**self._channel(self.id(), body['name'], body['type'], body.get('parent_id'))}
            channel['permission_overwrites'] = body.get('permission_overwrites', [])
            self.channels[channel['id']] = channel
            if body['type'] == 2:
                room = self._rooms[channel['id']] = Room(channel['id'], self.ENCRYPTED)
                self.later(room.follow())
            await self.dispatch('CHANNEL_CREATE', channel)
            return channel
        if request.method == 'PATCH':
            other = next(name for name, id in BOTS.items() if id == parts[2])
            self.later(self.move(other, body['channel_id'] and str(body['channel_id'])))
        return self.member(parts[2])

    async def api_channels(self, name: str, request: Any, parts: List[str], body: Any) -> Any:
        channel, method = self.channels[parts[0]], request.method
        if len(parts) == 1:
            if method == 'DELETE':
                del self.channels[parts[0]]
                await self.dispatch('CHANNEL_DELETE', channel)
            return channel
        if parts[1] == 'webhooks':
            hook = {'id': self.id(), 'type': 1, 'token': 'w' * 68, 'channel_id': parts[0], 'guild_id': SERVER}
            self._hooks[hook['id']] = {**hook, 'name': body['name'], 'avatar': None, 'application_id': None}
            return self._hooks[hook['id']]
        if 'pins' in parts:
            return None
        if len(parts) == 2:
            return await self.post(BOTS[name], parts[0], body)
        if parts[2] == 'bulk-delete':
            for id in body['messages']:
                del self.messages[str(id)]
            data = {'ids': [str(id) for id in body['messages']], 'channel_id': parts[0], 'guild_id': SERVER}
            return await self.dispatch('MESSAGE_DELETE_BULK', data)
        message = self.messages[parts[2]]
        if 'reactions' in parts:
            if method == 'PUT':
                data = {'user_id': BOTS[name], 'channel_id': parts[0], 'message_id': parts[2], 'guild_id': SERVER}
                emoji = {'id': None, 'name': parts[4]}
                await self.dispatch('MESSAGE_REACTION_ADD', {**data, 'emoji': emoji, 'burst': False, 'type': 0})
            return None
        if method == 'PATCH':
            return await self._edit(message, body)
        if method == 'DELETE':
            return await self._delete(message)
        return message

    async def post(self, author: str, channel: str, body: Dict[str, Any], **extra: Any) -> Dict[str, Any]:
        reference = body.get('message_reference')
        message = {
            'id': self.id(),
            'channel_id': channel,
            'author': user(author),
            'content': body.get('content') or '',
            'timestamp': discord.utils.utcnow().isoformat(),
            'edited_timestamp': None,
            'components': body.get('components') or [],
            'flags': body.get('flags') or 0,
            'type': 19 if reference else 0,
            **({'message_reference': {**reference, 'guild_id': SERVER}} if reference else {}),
            **{key: [] for key in ('mentions', 'mention_roles', 'attachments', 'embeds')},
            **{key: False for key in ('tts', 'mention_everyone', 'pinned')},
            **extra,
        }
        self.messages[message['id']] = message
        if self.OVERTAKEN and message['content'] == self.OVERTAKEN:
            self.OVERTAKEN = ''
            sent = discord.utils.utcnow() - datetime.timedelta(milliseconds=50)  # some clocks only tick every 16 ms
            message['timestamp'] = sent.isoformat()
            self._posted[channel].clear()
            await self._posted[channel].wait()
        await self.dispatch('MESSAGE_CREATE', {**message, 'guild_id': SERVER, 'member': self.member(author)})
        self._posted[channel].set()
        if self.CLICKS and message['components']:
            self.later(self._person(author, message))
        return message

    async def _edit(self, message: Dict[str, Any], body: Dict[str, Any]) -> Dict[str, Any]:
        message.update({key: body[key] or type(message[key])() for key in ('content', 'components') if key in body})
        message['edited_timestamp'] = discord.utils.utcnow().isoformat()
        await self.dispatch('MESSAGE_UPDATE', {**message, 'guild_id': SERVER})
        return message

    async def _delete(self, message: Dict[str, Any]) -> None:
        del self.messages[message['id']]
        data = {'id': message['id'], 'channel_id': message['channel_id'], 'guild_id': SERVER}
        await self.dispatch('MESSAGE_DELETE', data)

    # Webhooks and interactions

    async def api_webhooks(self, name: str, request: Any, parts: List[str], body: Any) -> Any:
        if parts[0] in BOTS.values():
            return await self._follow_up(request, parts, body)
        hook = self._hooks[parts[0]]
        if len(parts) <= 2 and request.method == 'POST':
            return await self.post(hook['id'], hook['channel_id'], body, webhook_id=hook['id'])
        if len(parts) <= 2:
            del self._hooks[parts[0]]
            return None
        message = self.messages[parts[3]]
        return await (self._edit(message, body) if request.method == 'PATCH' else self._delete(message))

    async def _person(self, bot: str, message: Dict[str, Any]) -> None:
        """Somebody uses every button, the menu and the commands."""
        items = [item for row in message['components'] for item in row['components']]
        for item in items:
            data = {'custom_id': item['custom_id'], 'component_type': item['type']}
            if item['type'] == 3:
                data['values'] = [item['options'][0]['value']]
            await self._interact(bot, 3, data, message=message)
        for command in self.commands[next(name for name, id in BOTS.items() if id == bot)]:
            await self._interact(bot, 2, {'id': command['id'], 'type': 1, 'name': command['name'], 'guild_id': SERVER})

    async def _interact(self, bot: str, type: int, data: Dict[str, Any], **extra: Any) -> None:
        id, token = self.id(), f'interaction-token-{len(self._interactions)}'
        channel = next(channel for channel in self.channels.values() if channel['name'] == 'text-1')
        self._interactions[id] = self._interactions[token] = {
            'at': time.monotonic(),
            'bot': bot,
            'channel': channel['id'],
            'answered': False,
            'private': None,  # of the defer, until the first follow-up
        }
        payload = {
            'id': id,
            'application_id': bot,
            'type': type,
            'token': token,
            'version': 1,
            'guild_id': SERVER,
            'channel_id': channel['id'],
            'channel': {**channel, 'permissions': '8'},
            'member': {**self.member(OWNER), 'permissions': '8'},
            'app_permissions': '8',
            'locale': 'en-US',
            'entitlements': [],
            'authorizing_integration_owners': {},
            'context': 0,
            'attachment_size_limit': 0,
            'data': data,
            **extra,
        }
        await self.dispatch('INTERACTION_CREATE', payload, only=next(name for name, own in BOTS.items() if own == bot))

    async def api_interactions(self, name: str, request: Any, parts: List[str], body: Any) -> Any:
        id = parts[0]
        interaction = self._interactions[id]
        if interaction['answered']:
            raise Refusal(40060)
        if time.monotonic() - interaction['at'] > 3:
            raise Refusal(10062)
        interaction['answered'] = True
        result: Dict[str, Any] = {'interaction': {'id': id, 'type': 2, 'response_message_id': None}}
        data = body.get('data') or {}
        if body['type'] == 5:
            interaction['private'] = bool((data.get('flags') or 0) & 64)
        elif body['type'] == 9:
            components = [
                {'type': 18, 'id': 1, 'component': {'type': 4, 'custom_id': item['custom_id'], 'value': 'text', 'id': 2}}
                if 'component' in row
                else {'type': 1, 'components': [{'type': 4, 'custom_id': item['custom_id'], 'value': 'text'}]}
                for row in data['components']
                for item in (row.get('components') or [row.get('component')])
            ]
            await self._interact(interaction['bot'], 5, {'custom_id': data['custom_id'], 'components': components})
        elif body['type'] == 4:
            message = await self._reply(interaction, data)
            interaction['original'] = message['id']
            result['interaction']['response_message_id'] = message['id']
            result['resource'] = {'type': 4, 'message': message}
        return result

    async def _reply(self, interaction: Dict[str, Any], data: Dict[str, Any]) -> Dict[str, Any]:
        fields = {'interaction': {'id': '1', 'type': 2, 'name': 'live-answer', 'user': user(OWNER)}}
        return await self.post(interaction['bot'], interaction['channel'], data, **fields)

    async def _follow_up(self, request: Any, parts: List[str], body: Any) -> Any:
        interaction = self._interactions[parts[1]]
        if len(parts) > 2:
            id = interaction['original'] if parts[3] == '@original' else parts[3]
            return await self._edit(self.messages[id], body)
        private, interaction['private'] = interaction['private'], None
        if private is not None:
            body = {**body, 'flags': 64 if private else 0}
        return await self._reply(interaction, body)


class Refusal(Exception):
    def __init__(self, code: int) -> None:
        self.code = code
