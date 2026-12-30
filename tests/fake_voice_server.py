"""A Discord voice server on 127.0.0.1, with real websockets and UDP, for tests of encrypted calls.

On the bot's side everything is the real library and the real davey. `FakeDiscord` is the main gateway: it places the bot in
a channel and moves it. `VoiceServer` is the server's end of one voice connection. `Group` is an encrypted call: it signs what
Discord would sign, and Alice in it is another real davey session.
"""

import asyncio
import hashlib
import json
import os
import socket
import struct
import time
import types
from unittest.mock import Mock

import aiohttp
import davey
import nacl.secret
from aiohttp import web

from discord.http import HTTPClient
from discord.voice_client import VoiceClient

BOT, ALICE, BOB = 42, 10, 11
MODE = 'aead_xchacha20_poly1305_rtpsize'
KEY = bytes(range(32))
NEW_DAVEY = hasattr(davey.DaveSession, 'prepare_transition')  # davey 0.2.0 and later
BARRIER = 99  # An opcode that nobody uses.

IDENTIFY, SELECT_PROTOCOL, READY, HEARTBEAT, SESSION_DESCRIPTION, HEARTBEAT_ACK, HELLO = 0, 1, 2, 3, 4, 6, 8
PREPARE_TRANSITION, EXECUTE_TRANSITION, TRANSITION_READY, PREPARE_EPOCH = 21, 22, 23, 24
EXTERNAL_SENDER, KEY_PACKAGE, PROPOSALS, COMMIT_WELCOME, COMMIT, WELCOME, INVALID = 25, 26, 27, 28, 29, 30, 31


async def until(condition, timeout=30.0):
    """Whether `condition` became true in time."""
    deadline = time.monotonic() + timeout
    while not condition() and time.monotonic() < deadline:
        await asyncio.sleep(0.002)
    return condition()


# --- The group messages that Discord signs ---------------------------------

# P-256, enough to sign with.
P = 2**256 - 2**224 + 2**192 + 2**96 - 1
N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
G = (
    0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296,
    0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5,
)


def _add(a, b):
    if a is None or b is None:
        return a or b
    if a[0] == b[0]:
        if (a[1] + b[1]) % P == 0:
            return None
        slope = (3 * a[0] * a[0] - 3) * pow(2 * a[1], -1, P)
    else:
        slope = (b[1] - a[1]) * pow(b[0] - a[0], -1, P)
    x = (slope * slope - a[0] - b[0]) % P
    return x, (slope * (a[0] - x) - a[1]) % P


def _times(k, point=G):
    result = None
    while k:
        if k & 1:
            result = _add(result, point)
        point, k = _add(point, point), k >> 1
    return result


def _der(n):
    body = n.to_bytes(n.bit_length() // 8 + 1, 'big')
    return b'\x02' + bytes([len(body)]) + body


def vec(data):
    """An MLS variable-length vector."""
    n = len(data)
    size = bytes([n]) if n < 64 else struct.pack('>H', n | 0x4000) if n < 16384 else struct.pack('>I', n | 0x80000000)
    return size + data


class Mls:
    """Signs proposals as the group's external sender."""

    def __init__(self, channel_id):
        self.group_id = struct.pack('>Q', channel_id)
        self.private = int.from_bytes(os.urandom(32), 'big') % (N - 1) + 1
        x, y = _times(self.private)
        public = b'\x04' + x.to_bytes(32, 'big') + y.to_bytes(32, 'big')
        self.sender = vec(public) + struct.pack('>H', 1) + vec(b'\x00\x01\x01\x00')

    def _sign(self, data):
        digest = int.from_bytes(hashlib.sha256(data).digest(), 'big')
        k = int.from_bytes(os.urandom(32), 'big') % (N - 1) + 1
        r = _times(k)[0] % N
        body = _der(r) + _der(pow(k, -1, N) * (digest + r * self.private) % N)
        return b'\x30' + bytes([len(body)]) + body

    def _propose(self, epoch, proposal):
        content = b'\x00\x01\x00\x01' + vec(self.group_id) + struct.pack('>QBI', epoch, 2, 0) + vec(b'') + b'\x02' + proposal
        return content + vec(self._sign(vec(b'MLS 1.0 FramedContentTBS') + vec(content)))

    def add(self, epoch, key_package):
        return self._propose(epoch, struct.pack('>H', 1) + key_package)

    def remove(self, epoch, leaf):
        return self._propose(epoch, struct.pack('>HI', 3, leaf))


class Peer:
    """Another person in the call. Uses davey as its documentation says."""

    def __init__(self, mls, user_id, channel_id):
        self.dave = davey.DaveSession(1, user_id, channel_id)
        self.dave.set_external_sender(mls.sender)
        self.key_package = self.dave.get_serialized_key_package()

    def commit(self, proposals):
        """Commit a `PROPOSALS` payload. The new keys are not in use before `enter`."""
        return self.dave.process_proposals(davey.ProposalsOperationType.append, proposals[1:])

    def enter(self, *, commit=None, welcome=None):
        self.dave.process_welcome(welcome) if welcome else self.dave.process_commit(commit)
        if NEW_DAVEY:
            self.dave.prepare_transition(0, 1)

    def hears(self, frame, speaker=BOT):
        return self.dave.decrypt(speaker, davey.MediaType.audio, frame)


# --- The voice server ------------------------------------------------------


class VoiceServer(asyncio.DatagramProtocol):
    """The server's end of one voice websocket and its UDP socket."""

    def __init__(self, discord, socket):
        self.discord, self.socket = discord, socket
        self.received = []  # From the websocket: a dict, or (opcode, bytes)
        self.audio = []  # From UDP, without the transport encryption
        self.barriers = 0
        self.seq = 0
        self.outbox = asyncio.Queue()

    # UDP
    def connection_made(self, transport):
        self.udp = transport

    def datagram_received(self, data, addr):
        if data[1] == 1:  # IP discovery
            reply = bytearray(74)
            reply[1] = 2
            reply[8:17] = b'127.0.0.1'
            reply[-2:] = struct.pack('>H', addr[1])
            self.udp.sendto(bytes(reply), addr)
        elif len(data) == 2:
            self.barriers += 1
        else:
            nonce = data[-4:] + bytes(20)
            self.audio.append(nacl.secret.Aead(KEY).decrypt(data[12:-4], data[:12], nonce))

    # The websocket
    async def write(self):
        while True:
            op, data = await self.outbox.get()
            self.seq += 1
            if isinstance(data, bytes):
                await self.socket.send_bytes(struct.pack('>HB', self.seq, op) + data)
            else:
                await self.socket.send_str(json.dumps({'op': op, 'seq': self.seq, 'd': data}))

    async def serve(self):
        writer = asyncio.ensure_future(self.write())
        self.send(HELLO, {'heartbeat_interval': 41250})
        try:
            async for message in self.socket:
                if message.type is aiohttp.WSMsgType.BINARY:
                    self.received.append((message.data[0], message.data[1:]))
                elif message.type is aiohttp.WSMsgType.TEXT:
                    await self.answer(json.loads(message.data))
        finally:
            writer.cancel()

    async def answer(self, frame):
        op = frame['op']
        if op == HEARTBEAT:
            self.send(HEARTBEAT_ACK, frame['d'])
        elif op == BARRIER:
            self.barriers += 1
        elif op == IDENTIFY:
            port = self.udp.get_extra_info('sockname')[1]
            self.send(READY, {'ssrc': 1, 'ip': '127.0.0.1', 'port': port, 'modes': [MODE]})
        elif op == SELECT_PROTOCOL:
            await self.discord.answers.wait()
            version = self.discord.version
            self.send(SESSION_DESCRIPTION, {'mode': MODE, 'secret_key': list(KEY), 'dave_protocol_version': version})
        else:
            self.received.append(frame)

    def send(self, op, data):
        self.outbox.put_nowait((op, data))

    async def settle(self):
        """Wait until the bot has handled everything we sent, and we have everything it sent."""
        self.send(BARRIER, {})
        ws, state = self.discord.state.ws, self.discord.state
        assert await until(lambda: self.outbox.empty() and ws.seq_ack == self.seq)
        # Its handlers run one after another, so this goes out after all they sent.
        expected = self.barriers + 2
        await ws.send_as_json({'op': BARRIER, 'd': None})
        state.send_packet(b'\x00\x00')
        assert await until(lambda: self.barriers == expected)

    # What the bot sent
    def key_packages(self):
        return [frame[1] for frame in self.received if isinstance(frame, tuple) and frame[0] == KEY_PACKAGE]

    def commits(self):
        return [frame[1] for frame in self.received if isinstance(frame, tuple) and frame[0] == COMMIT_WELCOME]

    def transitions(self, op):
        """The transitions it named in frames of this kind."""
        return [frame['d']['transition_id'] for frame in self.received if isinstance(frame, dict) and frame['op'] == op]


class FakeDiscord:
    """The main gateway, with one bot that joins channel 100. Use it with `async with`."""

    def __init__(self, version=1):
        self.version = version
        self.voices = []
        self.state_first = True  # Which of the two events a join or a move sends first.
        self.answers = asyncio.Event()  # Cleared, a voice server lets the bot wait in its handshake.
        self.answers.set()
        self.token = 0

    async def __aenter__(self):
        app = web.Application()
        app.router.add_get('/', self.serve_voice)
        self.runner = web.AppRunner(app, shutdown_timeout=1)
        await self.runner.setup()
        site = web.TCPSite(self.runner, '127.0.0.1', 0)
        await site.start()
        self.endpoint = '127.0.0.1:%d' % site._server.sockets[0].getsockname()[1]

        loop = asyncio.get_running_loop()
        self.http = HTTPClient(loop)
        self.http._HTTPClient__session = aiohttp.ClientSession()
        connect = self.http.ws_connect
        # The library always asks for TLS.
        self.http.ws_connect = lambda url, **kwargs: connect(url.replace('wss://', 'ws://'), **kwargs)
        guild = types.SimpleNamespace(id=1, me=types.SimpleNamespace(voice=None), voice_client=None)
        guild.change_voice_state = self.change_voice_state
        guild.get_channel = self.channel
        self.guild = guild
        connection = Mock(loop=loop, user=types.SimpleNamespace(id=BOT), http=self.http)
        client = Mock(_connection=connection, loop=loop)
        client.is_closed.return_value = False
        self.bot = VoiceClient(client, self.channel(100))
        self.state = self.bot._connection
        # The socket reader's thread begins by pausing itself. After the join, that would leave the bot deaf.
        assert await until(lambda: not self.state._socket_reader._idle_paused)
        return self

    async def __aexit__(self, *_):
        self.answers.set()
        try:
            await self.bot.disconnect(force=True)
        finally:
            await self.http._HTTPClient__session.close()
            await self.runner.cleanup()

    def channel(self, id):
        return types.SimpleNamespace(id=id, guild=self.guild, _get_voice_client_key=lambda: (1, 'guild_id'))

    async def serve_voice(self, request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        udp, voice = await asyncio.get_running_loop().create_datagram_endpoint(
            lambda: VoiceServer(self, ws), local_addr=('127.0.0.1', 0), family=socket.AF_INET
        )
        self.voices.append(voice)
        try:
            await voice.serve()
        finally:
            udp.close()
        return ws

    async def change_voice_state(self, *, channel, **_):
        if channel is not None:
            asyncio.ensure_future(self.placed_in(channel.id))

    async def placed_in(self, channel_id):
        self.token += 1
        server = {'token': f't{self.token}', 'guild_id': '1', 'endpoint': self.endpoint}
        events = [
            lambda: self.bot.on_voice_state_update({'channel_id': str(channel_id), 'session_id': 's'}),
            lambda: self.bot.on_voice_server_update(server),
        ]
        for event in events if self.state_first else events[::-1]:
            await event()

    @property
    def voice(self):
        """The newest voice connection."""
        return self.voices[-1]

    async def join(self):
        await self.bot.connect(reconnect=True, timeout=60)
        return self.voice

    async def move(self, channel_id):
        """Somebody drags the bot to another channel, which has another voice server."""
        count = len(self.voices)
        await self.placed_in(channel_id)
        assert await until(lambda: len(self.voices) > count and self.bot.is_connected())
        return self.voice


class Group:
    """The encrypted group of a call, with Alice in it."""

    def __init__(self, voice, channel_id=100):
        self.voice, self.channel_id = voice, channel_id
        self.mls = Mls(channel_id)
        self.epoch = 0
        self.bot_is_in = False
        self.alice = Peer(self.mls, ALICE, channel_id)

    def propose(self, *proposals):
        """The payload of a `PROPOSALS` frame."""
        return b'\x00' + vec(b''.join(proposals))

    def add_bot(self):
        """Alice commits the bot's newest key package. Returns the welcome for the bot."""
        remove = [self.mls.remove(self.epoch, 1)] if self.bot_is_in else []
        result = self.alice.commit(self.propose(*remove, self.mls.add(self.epoch, self.voice.key_packages()[-1])))
        self.alice.enter(commit=result.commit)
        self.epoch += 1
        self.bot_is_in = True
        return result.welcome

    async def admit(self, transition_id):
        """Add the bot and execute the transition. Returns whether the bot accepted."""
        assert await until(self.voice.key_packages)
        self.voice.send(WELCOME, struct.pack('>H', transition_id) + self.add_bot())
        await self.voice.settle()
        if transition_id in self.voice.transitions(INVALID):
            return False
        if transition_id:
            assert self.voice.transitions(TRANSITION_READY)[-1] == transition_id
            self.voice.send(EXECUTE_TRANSITION, {'transition_id': transition_id})
            await self.voice.settle()
        return True

    def add_bob(self):
        """Bob joins. Returns the payload of the proposals and of the commit."""
        proposals = self.propose(self.mls.add(self.epoch, Peer(self.mls, BOB, self.channel_id).key_package))
        return proposals, self.alice.commit(proposals).commit

    async def heard(self, text=b'hello'):
        """What reaches Alice of one frame of the bot: heard, plaintext, unreadable or silence."""
        frame = b'\xfc' + text
        self.voice.audio.clear()
        self.voice.discord.bot.send_audio_packet(frame, encode=False)
        await self.voice.settle()
        if not self.voice.audio:
            return 'silence'
        if self.voice.audio[0] == frame:
            return 'plaintext'
        try:
            return 'heard' if self.alice.hears(self.voice.audio[0]) == frame else 'garbled'
        except ValueError:
            return 'unreadable'
