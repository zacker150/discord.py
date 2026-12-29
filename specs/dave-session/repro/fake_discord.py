"""A voice server on 127.0.0.1 for the reproductions. Everything on the client side is the real library and real davey.

`Mls` signs the group messages Discord would sign. `Voice` is one voice connection as the server sees it: `send`
delivers a frame to the client, `sent` lists what the client sent, `audio` lists the frames that arrived over UDP with
the transport encryption removed. `Peer` is another person in the call.
"""

import asyncio
import contextlib
import hashlib
import json
import os
import socket
import struct
import sys
import types
from unittest.mock import Mock

import aiohttp
import davey
import nacl.secret

# DISCORD_PATH points at another copy of the library, such as one with ../proposed.patch applied.
sys.path.insert(0, os.environ.get('DISCORD_PATH') or os.path.join(os.path.dirname(__file__), '..', '..', '..'))

from discord.voice_client import VoiceClient  # noqa: E402

BOT, ALICE, BOB = 42, 10, 11
MODE = 'aead_xchacha20_poly1305_rtpsize'
KEY = bytes(range(32))
NEW_DAVEY = hasattr(davey.DaveSession, 'prepare_transition')  # davey 0.2.0 and later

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
    """The voice server's side of the MLS group."""

    def __init__(self, channel_id):
        self.group_id = struct.pack('>Q', channel_id)
        self.private = int.from_bytes(os.urandom(32), 'big') % (N - 1) + 1
        x, y = _times(self.private)
        self.public = b'\x04' + x.to_bytes(32, 'big') + y.to_bytes(32, 'big')
        self.sender = vec(self.public) + struct.pack('>H', 1) + vec(b'\x00\x01\x01\x00')

    def _sign(self, data):
        digest = int.from_bytes(hashlib.sha256(data).digest(), 'big')
        k = int.from_bytes(os.urandom(32), 'big') % (N - 1) + 1
        r = _times(k)[0] % N
        body = _der(r) + _der(pow(k, -1, N) * (digest + r * self.private) % N)
        return b'\x30' + bytes([len(body)]) + body

    def _propose(self, epoch, proposal):
        content = b'\x00\x01\x00\x01' + vec(self.group_id) + struct.pack('>QBI', epoch, 2, 0) + vec(b'') + b'\x02' + proposal
        return b'\x00' + vec(content + vec(self._sign(vec(b'MLS 1.0 FramedContentTBS') + vec(content))))

    @staticmethod
    def batch(*proposals):
        """Several proposals in one frame."""
        return b'\x00' + vec(b''.join(p[2 if p[1] < 64 else 3 :] for p in proposals))

    def add(self, epoch, key_package):
        return self._propose(epoch, struct.pack('>H', 1) + key_package)

    def remove(self, epoch, leaf):
        return self._propose(epoch, struct.pack('>HI', 3, leaf))


class Peer:
    """Another person in the call, using davey as its documentation says."""

    def __init__(self, mls, user_id, channel_id):
        self.dave = davey.DaveSession(1, user_id, channel_id)
        self.dave.set_external_sender(mls.sender)

    def commit(self, proposals):
        return self.dave.process_proposals(davey.ProposalsOperationType.append, proposals[1:])

    def enter(self, *, commit=None, welcome=None):
        self.dave.process_welcome(welcome) if welcome else self.dave.process_commit(commit)
        if NEW_DAVEY:
            self.dave.prepare_transition(0, 1)

    def hears(self, frame, speaker=BOT):
        return self.dave.decrypt(speaker, davey.MediaType.audio, frame)


class Voice(asyncio.DatagramProtocol):
    """The server's end of one voice websocket and its UDP socket."""

    def __init__(self):
        self.inbox, self.sent, self.audio = asyncio.Queue(), [], []
        self.seq, self.close_code, self.closed = 0, None, False
        self.fail_sends = False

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
        else:
            nonce = data[-4:] + bytes(20)
            self.audio.append(nacl.secret.Aead(KEY).decrypt(data[12:-4], data[:12], nonce))

    # What aiohttp's websocket offers the library
    async def receive(self):
        if self.closed:
            return aiohttp.WSMessage(aiohttp.WSMsgType.CLOSED, None, None)
        return await self.inbox.get()

    async def send_str(self, text):
        self._sent(json.loads(text))

    async def send_bytes(self, data):
        self._sent((data[0], data[1:]))

    def _sent(self, frame):
        if self.closed or self.fail_sends:
            raise aiohttp.ClientConnectionResetError('Cannot write to closing transport')
        self.sent.append(frame)

    async def close(self, code=1000):
        if not self.closed:
            self.closed, self.close_code = True, code
            self.inbox.put_nowait(aiohttp.WSMessage(aiohttp.WSMsgType.CLOSED, None, None))

    # What the server does
    def send(self, op, data):
        self.seq += 1
        if isinstance(data, bytes):
            message = aiohttp.WSMessage(aiohttp.WSMsgType.BINARY, struct.pack('>HB', self.seq, op) + data, None)
        else:
            message = aiohttp.WSMessage(aiohttp.WSMsgType.TEXT, json.dumps({'op': op, 'seq': self.seq, 'd': data}), None)
        self.inbox.put_nowait(message)

    def begin(self, version):
        self.send(2, {'ssrc': 1, 'ip': '127.0.0.1', 'port': self.udp.get_extra_info('sockname')[1], 'modes': [MODE]})
        self.send(4, {'mode': MODE, 'secret_key': list(KEY), 'dave_protocol_version': version})

    def ops(self):
        return [frame[0] if isinstance(frame, tuple) else frame['op'] for frame in self.sent]

    def key_packages(self):
        return [frame[1] for frame in self.sent if isinstance(frame, tuple) and frame[0] == 26]

    def count(self, op):
        return self.ops().count(op)


class Discord:
    """The main gateway, with one bot that joins channel 100."""

    def __init__(self):
        self.version = 1
        self.connections = []
        self.on_connect = lambda voice: voice.begin(self.version)
        self.state_first = True  # Which of the two events a join or a move sends first.
        self.token = 0
        guild = types.SimpleNamespace(id=1, me=types.SimpleNamespace(voice=None), voice_client=None)
        guild.change_voice_state = self.change_voice_state
        guild.get_channel = lambda id: self.channel(id)
        self.guild = guild
        http = types.SimpleNamespace(ws_connect=self.ws_connect)
        connection = Mock(loop=asyncio.get_running_loop(), user=types.SimpleNamespace(id=BOT), http=http)
        self.bot = VoiceClient(Mock(_connection=connection), self.channel(100))
        self.state = self.bot._connection

    def channel(self, id):
        return types.SimpleNamespace(id=id, guild=self.guild, _get_voice_client_key=lambda: (1, 'guild_id'))

    async def ws_connect(self, url, **_):
        _, voice = await asyncio.get_running_loop().create_datagram_endpoint(Voice, local_addr=('127.0.0.1', 0))
        self.connections.append(voice)
        self.on_connect(voice)
        return voice

    async def change_voice_state(self, *, channel, **_):
        if channel is not None:
            asyncio.ensure_future(self.placed_in(channel.id))

    async def placed_in(self, channel_id):
        self.token += 1
        events = [
            lambda: self.bot.on_voice_state_update({'channel_id': str(channel_id), 'session_id': 's'}),
            lambda: self.bot.on_voice_server_update({'token': f't{self.token}', 'guild_id': '1', 'endpoint': 'voice'}),
        ]
        for event in events if self.state_first else events[::-1]:
            await event()

    @property
    def voice(self):
        return self.connections[-1]

    async def connect(self):
        await self.bot.connect(reconnect=True, timeout=5)


async def until(condition, timeout=3.0):
    """Whether `condition` became true in time."""
    with contextlib.suppress(asyncio.TimeoutError):
        async with asyncio.timeout(timeout):
            while not condition():
                await asyncio.sleep(0.005)
    return condition()


def found(bug, shown, detail):
    print(f'{"REPRODUCED" if shown else "not reproduced"}  {bug}: {detail}  [davey {davey.__version__}]')
    sys.exit(0 if shown else 1)
