"""Discord's side of one voice connection. See specs/fakes-voice for the wire contract and choices."""

from __future__ import annotations

import asyncio
import collections
import contextlib
import ipaddress
import json
import re
import socket
import struct
import threading
import time
from dataclasses import dataclass
from unittest.mock import patch
from typing import Any, Optional, cast
from urllib.parse import parse_qs, urlsplit

import aiohttp
import nacl.bindings
import nacl.exceptions
import nacl.secret
from aiohttp import web
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL
from discord import Client, Guild, Intents
from discord.user import ClientUser
from discord.gateway import DiscordWebSocket, GatewayRatelimiter, VoiceKeepAliveHandler
from discord.voice_state import SocketReader

from . import payloads
from .clock import FakeClockLoop, until
from .voice_peer import Mls as Mls, Peer as Peer, Reader as Reader, reference, validate_package, vec as vec

IDENTIFY, SELECT_PROTOCOL, READY, HEARTBEAT, SESSION_DESCRIPTION, SPEAKING, ACK, RESUME, HELLO, RESUMED = range(10)
CONNECT, DISCONNECT, WANTS = 11, 13, 15
PREPARE, EXECUTE, TRANSITION_READY, EPOCH, SENDER, PACKAGE, PROPOSALS, COMMIT_WELCOME, COMMIT, WELCOME, INVALID = range(
    21, 32
)
AES = 'aead_aes256_gcm_rtpsize'
MODE = 'aead_xchacha20_poly1305_rtpsize'
HOST = '127.0.0.1'
KEY = bytes(range(32))  # Test traffic only.
DISCOVERY = struct.Struct('>HHI64sH')
BOT, ALICE = 42, 10
UNNUMBERED = (HELLO, READY, SESSION_DESCRIPTION, ACK, RESUMED)
STATE, SERVER = 'VOICE_STATE_UPDATE', 'VOICE_SERVER_UPDATE'
# Only these four codes have specific reconnect instructions besides 4006.
ADVICE = dict.fromkeys([4001, 4002, 4003, 4004, 4005, 4009, 4011, 4012, 4016, 4017, 4020], 'unspecified')
ADVICE.update({4006: 'new session', 4014: 'stop', 4015: 'resume', 4021: 'stop', 4022: 'stop'})


@dataclass(frozen=True)
class Close:
    code: int


@dataclass(frozen=True, init=False)
class Frame:
    op: int
    seq: Optional[int]
    _wire: Any

    def __init__(self, op, data, seq=None):
        object.__setattr__(self, 'op', op)
        object.__setattr__(self, 'seq', seq)
        if isinstance(data, bytes):
            prefix = b'' if seq is None else struct.pack('>H', seq)
            raw = prefix + bytes([op]) + data
        else:
            raw = json.dumps(dict(op=op, d=data, **({} if seq is None else {'seq': seq})))
        object.__setattr__(self, '_wire', raw)

    @property
    def data(self) -> Any:
        if isinstance(self._wire, bytes):
            return self._wire[1 if self.seq is None else 3 :]
        return json.loads(self._wire)['d']

    def wire(self):
        return self._wire


def host_of(endpoint):
    """The address behind a name that Placement.renamed made up."""
    return endpoint and re.sub(r'^voice\d+\.', '', endpoint)


class Placement:
    """Feed update the data of main gateway opcode 4. Dispatch each returned (name, data) pair.

    Use join for what somebody else does to the bot: a move or a kick by request.
    """

    def __init__(self, endpoint=HOST, *, guild=1, user=BOT, state_first=True):
        self.endpoint, self.guild, self.user = endpoint, str(guild), str(user)
        self.state_first = state_first
        self.channel = None
        self.generation = 0  # Allocations of a voice server so far. A socket belongs to one of them.
        self.token = 't0'
        self.expired = set()  # Tokens from before a join or a move
        self.violations = []
        self.next_ssrc = 1  # Of the next voice session
        # On the real Discord this is the ID of the gateway session that joined. Moves, kicks and rejoins keep it.
        self.session = 's1'
        self.state: dict = {}
        self.link: Optional[Link] = None

    def renamed(self):
        """The name of the next voice server. Each measured join and move had a new one, also in the same region.

        All of them lead to the same VoiceServer. The first name is its plain address.
        """
        if self.endpoint is None or not self.generation:
            return self.endpoint
        return f'voice{self.generation + 1}.{host_of(self.endpoint)}'

    def allocate(self, endpoint, *, new_token=True):
        self.generation += 1
        self.endpoint = endpoint
        if new_token:
            self.token = f't{self.generation}'
        body = dict(guild_id=self.guild, token=self.token, endpoint=endpoint)
        payloads.validate('voice_server_update', body)
        return SERVER, body

    def update(self, data, *, full=False, move_members=False, others_stay=False, session=None, requested=False):
        """session is the ID of the gateway session that asks. Without one, the ID stays as it is."""
        if not (
            isinstance(data, dict)
            and str(data.get('guild_id')) == self.guild
            and 'channel_id' in data
            and all(type(data.get(k)) is bool for k in ('self_mute', 'self_deaf'))
        ):
            self.violations.append('invalid gateway voice state update')
            return []
        channel = data['channel_id']
        if channel is not None:
            if not snowflake(channel):
                self.violations.append('invalid voice channel')
                return []
            channel = str(channel)
            if full and not move_members:
                return []
        elif self.channel is None:
            return []
        elif session is not None and str(session) != self.session:
            return []  # Only the session that joined can leave. Measured, specs/discord-behaviour.md.
        # Another gateway session has another ID, and a login needs the ID and the token of one allocation.
        taken = None not in (session, channel, self.channel) and str(session) != self.session
        changed = channel != self.channel or taken
        # Measured, specs/discord-behaviour.md: a move by request kept the token. The bot's own moves and joins changed it.
        keeps_token = requested and self.channel is not None
        if changed and self.channel is not None and self.link is not None:
            self.link.end(4014 if others_stay else 4022)
        if self.channel is None:
            self.join_host = self.endpoint
        self.channel = channel
        if channel is not None and session is not None:
            self.session = str(session)
        state = payloads.voice_state(
            self.user,
            guild_id=self.guild,
            channel_id=channel,
            session_id=self.session,
            self_mute=data['self_mute'],
            self_deaf=data['self_deaf'],
        )
        self.state = state
        events: list = [(STATE, state)]
        if channel is None:
            self.generation += 1
            self.endpoint = self.join_host
        elif changed:
            if not keeps_token:
                self.expired.add(self.token)
            events.append(self.allocate(self.renamed(), new_token=not keeps_token))
            if not self.state_first:
                events.reverse()
        return events

    def drop(self):
        """The main gateway session was dropped, which close code 4014 is for. Gateway(voice=[place]) calls this."""
        data = dict(guild_id=self.guild, channel_id=None, self_mute=False, self_deaf=False)
        return self.update(data, others_stay=True)

    def join(self, channel, *, self_mute=False, self_deaf=False, **options):
        """Put the bot into a channel, move it, or kick it with None, as somebody with the permission can."""
        data = dict(guild_id=self.guild, channel_id=channel, self_mute=self_mute, self_deaf=self_deaf)
        return self.update(data, requested=True, **options)


def snowflake(value):
    return (
        type(value) in (str, int)
        and str(value).isascii()
        and str(value).isdigit()
        and len(str(value)) <= 20
        and 0 < int(value) < 2**64
    )


def validate_event(frame, version):
    op, data, seq = frame.op, frame.data, frame.seq
    if op == WANTS:
        raise NotImplementedError('server Media Sink Wants not modelled')
    if type(op) is not int or (seq is not None and (type(seq) is not int or not 0 <= seq < 65536)):
        raise ValueError('invalid voice envelope')
    if seq is not None and (op in UNNUMBERED or (version < 8 and not isinstance(data, bytes))):
        raise ValueError('unexpected sequence')
    if op == ACK and version < 8:
        if type(data) is not int:
            raise ValueError('expected integer heartbeat reply')
        return
    fields = {
        HELLO: {'v': int, 'heartbeat_interval': int},
        READY: {'ssrc': int, 'ip': str, 'port': int, 'modes': list},
        SESSION_DESCRIPTION: {'mode': str, 'secret_key': list, 'dave_protocol_version': int},
        ACK: {'t': int},
        CONNECT: {'user_ids': list},
        DISCONNECT: {'user_id': str},
        SPEAKING: {'user_id': str, 'ssrc': int, 'speaking': int},
        PREPARE: {'transition_id': int, 'protocol_version': int},
        EXECUTE: {'transition_id': int},
        EPOCH: {'epoch': int, 'protocol_version': int},
    }
    if op == RESUMED and data is None:
        return
    if op in (SENDER, PROPOSALS, COMMIT, WELCOME):
        if seq is None or not isinstance(data, bytes) or not data:
            raise ValueError('expected binary voice event')
        return
    if op not in fields or not isinstance(data, dict) or any(type(data.get(k)) is not t for k, t in fields[op].items()):
        raise ValueError('invalid voice event')
    if op == SESSION_DESCRIPTION and (
        len(data['secret_key']) != 32 or any(type(x) is not int or not 0 <= x < 256 for x in data['secret_key'])
    ):
        raise ValueError('invalid session key')
    if op == READY and not all(isinstance(mode, str) for mode in data['modes']):
        raise ValueError('invalid modes')
    if op == CONNECT and (
        not data['user_ids'] or not all(isinstance(uid, str) and snowflake(uid) for uid in data['user_ids'])
    ):
        raise ValueError('invalid user list')


class Buffer:
    """Absolute positions internally. Only the wire counter wraps. Eviction is explicit."""

    def __init__(self):
        self.sent = self.floor = self.acked = 0
        self.history = collections.deque()

    def send(self, item):
        self.sent += 1
        self.history.append(item)
        return item

    def evict(self, through):
        while self.history and self.floor < through:
            self.history.popleft()
            self.floor += 1

    def acknowledge(self, seq):
        if type(seq) is not int or not -1 <= seq < 65536:
            raise ValueError('invalid seq_ack')
        if seq == -1:
            absolute = 0
        else:
            absolute = self.sent - (self.sent - seq) % 65536
            if absolute <= 0:
                raise ValueError('unknown seq_ack')
        if not self.acked <= absolute <= self.sent:
            raise ValueError('future or decreasing seq_ack')
        self.acked = absolute

    def replay(self):
        if self.acked < self.floor:
            return None
        return list(self.history)[self.acked - self.floor :]


class Transitions:
    """DAVE send context. Other members are ready unless the test holds them."""

    def __init__(self, now, version, *, timeout=None, allow_legacy=False):
        self.now, self.version, self.timeout = now, version, timeout
        self.allow_legacy = allow_legacy
        self.finished, self.membership_ids = set(), set()
        self.group: Optional[Group] = None
        self.package, self.epoch = None, 0
        self.pending, self.preparing = None, version
        self.others_ready, self.ready, self.readd = True, False, False

    def _reset_group(self):
        self.epoch, self.package, self.readd = 0, None, False
        self.membership_ids.clear()
        if self.group is not None:
            self.group._reset()

    def prepare_epoch(self, epoch, version=1):
        if epoch < 1 or version != 1 or self.pending is not None:
            raise ValueError('invalid epoch preparation')
        self.preparing = version
        if epoch == 1:
            self._reset_group()
        return Frame(EPOCH, dict(epoch=epoch, protocol_version=version))

    def check_id(self, tid):
        if self.pending is not None or type(tid) is not int or not 0 <= tid < 65536:
            raise ValueError('overlapping transition or invalid ID')

    def prepare(self, tid, version, *, op=PREPARE, message=b''):
        self.check_id(tid)
        if version not in (0, 1) or (not version and not self.allow_legacy):
            raise ValueError('unsupported DAVE version')
        if op == PREPARE:
            frame = Frame(op, dict(protocol_version=version, transition_id=tid))
            self.membership_ids.discard(tid)
        elif op in (WELCOME, COMMIT) and message:
            frame = Frame(op, struct.pack('>H', tid) + message)
            self.membership_ids.add(tid)
            self.epoch += 1
            self.readd = False
        else:
            raise ValueError('missing commit or welcome')
        self.pending = tid
        self.preparing = version
        self.started = self.now()
        self.ready = False
        if self.pending == 0:
            self._execute()
        return frame

    def script(self, op, data):
        """Explicit server schedule. New announcements overtake old ones, stale executions only go on the wire."""
        if op == EXECUTE:
            if data['transition_id'] == self.pending:
                self.advance(expired=True)
        elif op in (PREPARE, EPOCH, WELCOME, COMMIT):
            if self.pending is not None:
                self.finished.add(self.pending)
                self.pending = None
            if op == EPOCH:
                self.prepare_epoch(data['epoch'], data['protocol_version'])
            elif op == PREPARE:
                self.prepare(data['transition_id'], data['protocol_version'])
            else:
                self.prepare(int.from_bytes(data[:2], 'big'), 1, op=op, message=data[2:])
        else:
            raise ValueError('not a transition')
        return Frame(op, data)

    def sole(self):
        return [self.prepare_epoch(1), self.prepare(0, 1)]

    def _execute(self):
        tid, self.pending = self.pending, None
        self.finished.add(tid)
        self.version = self.preparing
        if not self.version:
            self._reset_group()
        return [Frame(EXECUTE, dict(transition_id=tid))] if tid else []

    def advance(self, *, expired=False):
        if self.pending is not None and (
            expired
            or (self.ready and self.others_ready)
            or (self.timeout is not None and self.now() >= self.started + self.timeout)
        ):
            return self._execute()
        return []

    def answer(self, op, tid):
        if type(tid) is not int:
            raise ValueError('unannounced transition')
        if op == INVALID and tid in self.membership_ids:
            self.membership_ids.discard(tid)
            if self.pending == tid:
                self.pending = None
            self.readd = True
            return []
        if op == TRANSITION_READY and tid in self.finished and tid != self.pending:
            return []
        if tid != self.pending:
            raise ValueError('unannounced transition')
        if op != TRANSITION_READY:
            raise ValueError('unexpected transition reply')
        self.ready = True
        return self.advance()


class VoiceRules:
    """A session can span several sockets. The caller chooses when to open, drop, evict or expire.

    Each session has a new SSRC, unless `ssrc` is given. Then all have that one.
    """

    def __init__(
        self,
        place,
        now,
        *,
        port=5000,
        ssrc=None,
        aes=False,
        legacy=False,
        peer_version=1,
        sees_port=None,
        heartbeat_timeout=None,
        transition_timeout=None,
        endpoint=None,
    ):
        self.place, self.now, self.port = place, now, port
        self.given_ssrc = self.ssrc = ssrc
        self.dropped = []
        self.endpoint, self.sees_port = endpoint, sees_port
        self.legacy, self.peer_version = legacy, peer_version
        self.modes = [AES, MODE] if aes else [MODE]
        self.heartbeat_timeout, self.transition_timeout = heartbeat_timeout, transition_timeout
        self.violations = place.violations
        self.received, self.datagrams, self.audio, self.nonces = [], [], [], []
        self.used_packages = set()
        self.generation = self.closed = None
        self.authenticated, self.version = False, 8
        self._reset(0)

    def _reset(self, version):
        self.last_nonce = None
        self.buffer = Buffer()
        self.candidates = {}
        self.mode = self.source = self.chosen = None
        self.speaking, self.wants, self.commits = [], {}, []
        self.announced = []  # The SSRC of each SPEAKING. Only audio with the last one is heard.
        self.dave = Transitions(self.now, version, timeout=self.transition_timeout, allow_legacy=self.legacy)

    @property
    def group(self):
        return self.dave.group

    @property
    def package(self):
        return self.dave.package

    def open(self, version=8):
        self.authenticated, self.closed = False, None
        if type(version) is not int or version < 4:
            return self.reject(4020, 'missing or discontinued gateway version')
        self.version = min(version, 8)
        self.last_beat = self.now()
        return [Frame(HELLO, dict(v=self.version, heartbeat_interval=41250))]

    def close(self, code):
        self.closed = code
        self.authenticated = False
        if code in (4006, 4009, 4014, 4021, 4022):
            self.generation = None
        return [Close(code)]

    def reject(self, code, reason):
        self.violations.append(f'{code} {reason}')
        return self.close(code)

    def send(self, op, data):
        """Number replayable events even while no socket is connected."""
        numbered = isinstance(data, bytes) or (self.version >= 8 and op not in UNNUMBERED)
        frame = Frame(op, data, (self.buffer.sent + 1) % 65536 if numbered else None)
        validate_event(frame, self.version)
        return self.buffer.send(frame) if numbered else frame

    def emit(self, frames):
        return [self.send(f.op, f.data) for f in frames]

    def tick(self):
        if (
            self.closed is None
            and self.heartbeat_timeout is not None
            and self.now() >= self.last_beat + self.heartbeat_timeout
        ):
            return self.close(4009)
        if self.generation != self.place.generation:
            return []
        frames = self.emit(self.dave.advance())
        return frames if self.authenticated else []

    def receive(self, raw) -> list:
        if self.closed is not None:
            return []
        self.received.append(raw)
        if isinstance(raw, bytes):
            if not raw or raw[0] not in (PACKAGE, COMMIT_WELCOME):
                return self.reject(4001, 'unknown binary opcode')
            op, data = raw[0], raw[1:]
        else:
            try:
                body = json.loads(raw)
            except (TypeError, ValueError, RecursionError):
                return self.reject(4020, 'invalid JSON')
            if not isinstance(body, dict) or type(body.get('op')) is not int:
                return self.reject(4020, 'missing opcode')
            op, data = body['op'], body.get('d')
            if op not in (IDENTIFY, RESUME, SELECT_PROTOCOL, HEARTBEAT, SPEAKING, WANTS, TRANSITION_READY, INVALID):
                return self.reject(4001, 'unknown JSON opcode')
            if not (op == HEARTBEAT and self.version < 8) and not isinstance(data, dict):
                return self.reject(4002 if op == IDENTIFY else 4020, 'invalid payload')
        return self._handle(op, data)

    def _handle(self, op, data: Any):
        try:
            if op in (IDENTIFY, RESUME):
                return self._authenticate(op, data)
            if not self.authenticated:
                return self.reject(4003, 'identify first')
            if self.generation != self.place.generation:
                return self.reject(4006, 'stale voice allocation')
            if op == HEARTBEAT:
                nonce = data if self.version < 8 else data['t']
                if type(nonce) is not int:
                    raise ValueError('invalid heartbeat nonce')
                if self.version >= 8:
                    self.buffer.acknowledge(data.get('seq_ack', -1))
                self.last_beat = self.now()
                return [Frame(ACK, nonce if self.version < 8 else dict(t=nonce))]
            if op == SELECT_PROTOCOL:
                return self._select(data)
            if op == WANTS and self.version >= 5:
                for key, value in data.items():
                    valid = key == 'any' or key == '0' or (snowflake(key) and int(key) < 2**32)
                    if not valid or type(value) is not int or not 0 <= value <= 100:
                        raise ValueError('invalid sink map')
                self.wants = data
                return []
            if op == SPEAKING:
                mask = data['speaking']
                if type(mask) is not int or not 0 <= mask <= 7 or type(data['delay']) is not int or data['delay'] != 0:
                    raise ValueError('invalid speaking flags or delay')
                if type(data['ssrc']) is not int or not 0 <= data['ssrc'] < 2**32:
                    raise ValueError('invalid SSRC')
                # Measured: it counts before Select Protocol too, and Discord doesn't mind the SSRC of another session.
                self.speaking.append(mask)
                self.announced.append(data['ssrc'])
                return []
            if self.mode is None:
                raise ValueError('select protocol first')
            if op in (TRANSITION_READY, INVALID):
                return self.emit(self.dave.answer(op, data['transition_id']))
            if op == PACKAGE:
                # The whitepaper specifies MLSMessage. davey sends its KeyPackage body.
                if data.startswith(b'\0\1\0\5'):
                    data = data[4:]
                if not self.dave.preparing or data in self.used_packages or (self.dave.epoch and not self.dave.readd):
                    raise ValueError('unexpected or reused key package')
                validate_package(data, int(self.place.user))
                self.dave.package = data
                return []
            if op == COMMIT_WELCOME and self.group is not None:
                if not self.dave.epoch and not self.package:
                    raise ValueError('missing initial key package')
                return self.group.submit(data)
            raise ValueError('unexpected opcode')
        except (ValueError, KeyError, TypeError, IndexError, struct.error) as exc:
            return self.reject(4020, str(exc))

    def _authenticate(self, op, data):
        p = self.place
        if self.authenticated:
            return self.reject(4005, 'already authenticated')
        if not all(isinstance(data.get(k), str) for k in ('server_id', 'session_id', 'token')) or (
            op == IDENTIFY and not isinstance(data.get('user_id'), str)
        ):
            return self.reject(4002, 'malformed credentials')
        if data['server_id'] != p.guild:
            return self.reject(4011, 'unknown server')
        if self.endpoint is not None and self.endpoint != host_of(p.endpoint):
            return self.reject(4006, 'replaced endpoint')
        # Measured: a login with the data from before a move gets 4006, although only its token is wrong.
        if not p.endpoint or not p.channel or data['session_id'] != p.session or data['token'] in p.expired:
            return self.reject(4006, 'unknown session or unavailable server')
        if data['token'] != p.token or (op == IDENTIFY and data['user_id'] != p.user):
            return self.reject(4004, 'incorrect token or user')
        if op == RESUME:
            if self.generation != p.generation:
                return self.reject(4006, 'no session to resume')
            replay = []
            if self.version >= 8:
                ack = data.get('seq_ack', -1)
                previous = self.buffer.acked
                try:
                    self.buffer.acknowledge(ack)
                except ValueError:
                    return self.reject(4006, 'invalid resume sequence')
                replay = self.buffer.replay()
                if replay is None:
                    self.buffer.acked = previous
                    return self.close(4006)
                self.buffer.evict(self.buffer.acked)
            self.authenticated = True
            return [Frame(RESUMED, None), *replay]
        maximum = data.get('max_dave_protocol_version', 0)
        if type(maximum) is not int or maximum < 0:
            return self.reject(4002, 'invalid DAVE maximum')
        version = min(maximum, self.peer_version, 1)
        if not version and not self.legacy:
            return self.reject(4017, 'DAVE required')
        self.generation = p.generation
        self.authenticated = True
        self._reset(version)
        if self.given_ssrc is None:
            # Measured: it grows with each session. The numbers between belong to others.
            self.ssrc = p.next_ssrc
            p.next_ssrc += 4
        return [Frame(READY, dict(ssrc=self.ssrc, ip=HOST, port=self.port, modes=self.modes))]

    def _select(self, data: Any):
        if self.mode is not None:
            return self.reject(4006, 'second protocol selection')
        if data['protocol'] != 'udp':
            return self.reject(4012, 'unknown transport')
        chosen = data['data']
        mode = chosen['mode']
        if mode not in self.modes:
            return self.reject(4016, 'unavailable encryption mode')
        address, port = chosen['address'], chosen['port']
        if not isinstance(address, str) or type(port) is not int or not 0 < port < 65536:
            raise ValueError('bad address or port')
        ipaddress.ip_address(address)
        if self.candidates and (address, port) not in self.candidates:
            raise ValueError('wrong discovery address')
        self.mode, self.chosen = mode, chosen
        self.source = self.candidates.get((address, port), (address, port))
        return [Frame(SESSION_DESCRIPTION, dict(mode=mode, secret_key=list(KEY), dave_protocol_version=self.dave.version))]

    def wanted(self, ssrc):
        return self.wants.get(str(ssrc), self.wants.get('any', 100)) > 0

    @property
    def objection(self):
        """What is wrong with audio that arrives now, or None."""
        if not self.announced:
            return 'audio before speaking'
        if self.announced[-1] != self.ssrc:
            return 'audio after speaking with another SSRC'

    def expects(self, address):
        """Is this where the bot of the current connection sends its audio from?"""
        return self.authenticated and self.generation == self.place.generation and self.source == address

    def udp(self, packet, address):
        """Return a discovery response, a close, or nothing for an accepted audio packet."""
        packet = bytes(packet)  # discord.py sends a bytearray
        self.datagrams.append(packet)
        if packet[:1] == b'\0':
            if len(packet) != DISCOVERY.size:
                return self.reject(4020, 'bad discovery length')
            kind, size, ssrc, padding, port = DISCOVERY.unpack(packet)
            if (kind, size, ssrc) != (1, 70, self.ssrc) or any(padding) or port:
                return self.reject(4020, 'bad discovery fields')
            ip, source = address
            port = self.sees_port if self.sees_port is not None else source
            self.candidates[ip, port] = address
            return [DISCOVERY.pack(2, 70, self.ssrc, ip.encode('ascii'), port)]
        if not self.expects(address):
            self.dropped.append((packet, address))
            return []
        if self.objection:
            return self.reject(4020, self.objection)
        if (
            len(packet) < 32
            or packet[0] >> 6 != 2
            or packet[1] != 120
            or struct.unpack_from('>I', packet, 8)[0] != self.ssrc
        ):
            return self.reject(4020, 'invalid RTP header')
        header = 12 + 4 * (packet[0] & 15) + (4 if packet[0] & 16 else 0)
        if len(packet) < header + 20:
            return self.reject(4020, 'short RTP packet')
        nonce = packet[-4:]
        try:
            if self.mode == AES:
                frame = nacl.bindings.crypto_aead_aes256gcm_decrypt(
                    packet[header:-4], packet[:header], nonce + bytes(8), KEY
                )
            else:
                frame = nacl.secret.Aead(KEY).decrypt(packet[header:-4], packet[:header], nonce + bytes(20))
        except (ValueError, nacl.exceptions.CryptoError):
            return self.reject(4020, 'invalid transport encryption')
        if self.dave.version and not frame.endswith(b'\xfa\xfa') and frame != b'\xf8\xff\xfe':
            return self.reject(4020, 'unencrypted DAVE frame')
        counter = int.from_bytes(nonce, 'big')
        # A failed send consumes a nonce without reaching this receiver.
        if self.last_nonce is not None and counter <= self.last_nonce:
            return self.reject(4020, 'non-incrementing nonce')
        self.last_nonce = counter
        self.nonces.append(nonce)
        self.audio.append(frame)
        return []


class Group:
    """An MLS group with a real second participant. The test schedules the arrival of Alice's commit."""

    def __init__(self, rules):
        self.rules = rules
        channel = int(rules.place.channel)
        self.mls = Mls(channel)
        if rules.group is not None or rules.dave.epoch:
            raise ValueError('group already exists')
        rules.dave.group = self
        self._reset()

    def check_owner(self):
        if self.rules.group is not self:
            raise ValueError('replaced group')

    @property
    def epoch(self):
        self.check_owner()
        return self.rules.dave.epoch

    def _reset(self):
        self.alice = Peer(self.mls, ALICE, int(self.rules.place.channel))
        self.proposals = {}
        self.additions = {}
        self.transition_id = 1
        self.bot_leaf = 1

    def start(self):
        self.check_owner()
        return [
            self.rules.send(CONNECT, dict(user_ids=[str(ALICE)])),
            self.rules.send(SENDER, self.mls.sender),
            self.rules.send(PROPOSALS, self.propose(add=self.alice.key_package)),
        ]

    def propose(self, *, add=None, remove=None):
        messages = []
        if remove is not None:
            messages.append(self.mls.remove(self.epoch, remove))
        if add is not None:
            messages.append(self.mls.add(self.epoch, add))
        for message in messages:
            ref = reference(b'Proposal', message[2:])
            self.proposals[ref] = message
            if add is not None and message == messages[-1]:
                self.additions[ref] = reference(b'KeyPackage', add)
        return b'\0' + vec(b''.join(messages))

    def revoke(self, ref):
        self.check_owner()
        del self.proposals[ref]
        self.additions.pop(ref, None)
        return self.rules.send(PROPOSALS, b'\1' + vec(vec(ref)))

    def admit(self, tid, *, corrupt=False):
        """Alice wins. A single commit can remove and re-add the bot."""
        self.check_owner()
        r = self.rules
        r.dave.check_id(tid)
        if not r.package:
            raise ValueError('no new package')
        proposals = self.propose(add=r.package, remove=self.bot_leaf if r.dave.readd else None)
        result = self.alice.commit(proposals)
        assert result and result.welcome
        self.alice.enter(commit=result.commit)
        r.used_packages.add(r.package)
        r.dave.package = None
        self._won()
        message = b'invalid' if corrupt else result.welcome
        return r.emit([r.dave.prepare(tid, 1, op=WELCOME, message=message)])

    def _won(self):
        self.proposals.clear()
        self.additions.clear()

    def submit(self, data):
        """Validate a public commit's epoch, references and welcome recipients before announcing it."""
        r = Reader(data)
        if r.take(4) != b'\0\1\0\1' or r.vector() != self.mls.group_id:
            raise ValueError('expected a public commit for this group')
        if r.number(8) != self.epoch:
            return []
        if r.number(1) != 1:
            raise ValueError('expected a member commit')
        leaf = r.number(4)
        r.vector()
        if r.number(1) != 3:
            raise ValueError('not a commit')
        refs = Reader(r.vector())
        seen = []
        while refs.pos < len(refs.data):
            if refs.number(1) != 2:
                raise ValueError('inline proposal')
            seen.append(refs.vector())
        if not seen or sorted(seen) != sorted(self.proposals):
            return []
        if r.number(1):
            r.vector()  # UpdatePath leaf encryption key
            r.vector()  # signature key
            if r.number(2) != 1:
                raise ValueError('wrong credential type')
            r.vector()
            for _ in range(5):
                r.vector()
            if r.number(1) != 3:
                raise ValueError('wrong leaf source')
            for _ in range(4):
                r.vector()  # parent hash, extensions, signature, path nodes
        for _ in range(3):
            r.vector()  # signature, confirmation, membership
        commit = data[: r.pos]
        if self.additions:
            if r.number(2) != 2:
                raise ValueError('missing welcome')
            recipients = Reader(r.vector())
            ids = []
            while recipients.pos < len(recipients.data):
                ids.append(recipients.vector())
                recipients.vector()
                recipients.vector()
            if sorted(ids) != sorted(self.additions.values()):
                raise ValueError('wrong welcome recipients')
            r.vector()
        r.end()
        self.rules.dave.check_id(self.transition_id)
        if self.epoch == 0 and self.additions:
            self.alice.enter(welcome=data[len(commit) :])
        frame = self.rules.dave.prepare(self.transition_id, 1, op=COMMIT, message=commit)
        self.rules.commits.append(data)
        if self.rules.package:
            self.rules.used_packages.add(self.rules.package)
            self.rules.dave.package = None
        self.bot_leaf = leaf
        self._won()
        return self.rules.emit([frame])


class Link:
    """Only the current owner can change the resumable session."""

    def __init__(self, server, version):
        self.server = server
        self.socket: Optional[web.WebSocketResponse] = None
        self.reading = False
        self.pings = self.pongs = 0
        self.outbox = asyncio.Queue()
        self.close_code = None
        self.ended = asyncio.Event()
        self.received, self.sent, self.pending = [], [], []
        self.early = []  # audio that arrived before SPEAKING with its SSRC
        self.objection = None  # what is wrong with it
        self.left = False  # The bot closed the websocket, so everything it sent has arrived.
        self.processor = None
        self.allocation = server.place.generation
        if server.owner is not None:
            server.owner.end(1000)
        server.owner = self
        self.push(server.rules.open(version))

    @property
    def authenticated(self):
        """A placement can disconnect a known member. A network cut can end any socket."""
        return self.server.owner is self and self.server.rules.authenticated

    def push(self, frames):
        for frame in frames:
            if self.ended.is_set():
                return
            if isinstance(frame, Close):
                self.end(frame.code)
                return
            validate_event(frame, self.server.rules.version)
            if frame.op != HELLO and not self.authenticated:
                raise ValueError('unauthenticated voice link')
            self.outbox.put_nowait(frame)

    def end(self, code):
        if self.ended.is_set():
            return
        self.ended.set()
        self.terminal = Close(code)
        if self.server.place.link is self:
            self.server.place.link = None
        if self is self.server.owner:
            self.server.owner = None
            if self.server.rules.closed is None:
                self.server.rules.close(code)
        if self.processor is not None:
            self.processor.cancel()
        self.pending.clear()
        self.outbox.put_nowait(self.terminal)

    def process(self, raw):
        if self is not self.server.owner:
            return
        if self.allocation != self.server.place.generation:
            self.end(4006)
            return
        try:
            self.push(self.server.rules.receive(raw))
            if self.early and not self.server.rules.objection:
                early, self.early = self.early, []
                for packet, address in early:
                    self.server.datagram_received(packet, address)
            if self.authenticated:
                self.server.place.link = self
        except Exception as exc:
            self.server.errors.append(exc)
            self.end(1011)

    async def release(self):
        await self.server.gates['handshake'].wait()
        batch, self.pending = self.pending, []
        for raw in batch:
            self.process(raw)
        self.processor = None

    async def send_str(self, raw):
        if self.ended.is_set():
            if self.close_code is not None or self is not self.server.link:
                raise ConnectionResetError('closed voice socket')
            # A server close can cross a client write in flight.
            return
        self.received.append(raw)
        if len(self.received) == 1 and not self.server.gates['handshake'].is_set():
            self.processor = asyncio.create_task(self.release())
        if self.processor is not None:
            self.pending.append(raw)
        else:
            self.process(raw)

    send_bytes = send_str

    async def seen(self):
        """Wait until the bot has handled every frame that was pushed so far, or the link has ended.

        What it sent meanwhile on this websocket has arrived by then. UDP has no such order. On loopback this
        is a WebSocket ping (RFC 6455, section 5.5.2), which aiohttp answers when the bot reads the next frame.
        """
        await until(lambda: self.ended.is_set() or self.reading and self.outbox.empty())
        if self.socket is None or self.ended.is_set():
            return
        self.pings += 1
        number = self.pings
        try:
            await self.socket.ping(str(number).encode())
        except ConnectionError:
            pass  # The bot is leaving. The task that reads from it notices that.
        await until(lambda: self.ended.is_set() or self.pongs >= number)

    async def next_frame(self):
        self.reading = True
        try:
            frame = await self.outbox.get()
        finally:
            self.reading = False
        if isinstance(frame, Frame) and not self.ended.is_set():
            gate = self.server.gates[frame.op]
            if not gate.is_set():
                waits = [asyncio.create_task(event.wait()) for event in (gate, self.ended)]
                try:
                    await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for task in waits:
                        task.cancel()
                    await asyncio.gather(*waits, return_exceptions=True)
            if self.allocation != self.server.place.generation:
                self.end(4006)
        if self.ended.is_set():
            frame = self.terminal
            self.close_code = frame.code
        self.sent.append(frame)
        return frame

    async def receive(self):
        if self.close_code is not None:
            await asyncio.sleep(0)
            return aiohttp.WSMessage(aiohttp.WSMsgType.CLOSED, None, None)
        frame = await self.next_frame()
        if isinstance(frame, Close):
            return aiohttp.WSMessage(aiohttp.WSMsgType.CLOSE, frame.code, '')
        raw = frame.wire()
        kind = aiohttp.WSMsgType.BINARY if isinstance(raw, bytes) else aiohttp.WSMsgType.TEXT
        return aiohttp.WSMessage(kind, raw, '')

    async def close(self, code=1000):
        if self.close_code is None:
            self.left = not self.ended.is_set()
            self.end(code)
            self.close_code = self.terminal.code
            await self.server.gates['close'].wait()

    async def write(self, ws):
        while True:
            frame = await self.next_frame()
            if isinstance(frame, Close):
                await ws.close(code=frame.code)
                return
            raw = frame.wire()
            if isinstance(raw, bytes):
                await ws.send_bytes(raw)
            else:
                await ws.send_str(raw)


def open_gate():
    event = asyncio.Event()
    event.set()
    return event


class VoiceServer(asyncio.DatagramProtocol):
    """One loopback endpoint per bot. Pass place.update to a separate gateway or use Call."""

    def __init__(self, *, memory=False, place=None, **options):
        self.memory, self.options = memory, options
        self.place = place or Placement()
        self.host = host_of(self.place.endpoint)
        self.gates = collections.defaultdict(open_gate)
        self.links, self.plan = [], collections.deque()
        self.refuse = collections.deque()  # HTTP statuses for the next websockets, or 0 to hang up
        self.owner = None
        self.errors, self.expected = [], []
        self.delayed, self.incoming = collections.deque(), asyncio.Queue()
        self.asked = asyncio.Event()
        self.judging = set()

    @property
    def link(self):
        return self.links[-1]

    @property
    def endpoint(self):
        """The name under which the bot finds this server now. It changes with each move."""
        return self.place.endpoint if self.serves(self.place.endpoint) else self.host

    def serves(self, endpoint):
        return host_of(endpoint) == self.host

    async def __aenter__(self):
        try:
            await self.start()
        except BaseException:
            await self.shutdown()
            raise
        return self

    async def start(self):
        loop = asyncio.get_running_loop()
        port = 5000
        if not self.memory:
            self.udp, _ = await loop.create_datagram_endpoint(lambda: self, local_addr=(HOST, 0), family=socket.AF_INET)
            port = self.udp.get_extra_info('sockname')[1]
            app = web.Application()
            app.router.add_get('/', self.serve)
            self.runner = web.AppRunner(app)
            await self.runner.setup()
            await web.TCPSite(self.runner, HOST, 0).start()
            self.host = f'{HOST}:{self.runner.addresses[0][1]}'
            if self.place.endpoint == HOST and not self.place.generation:
                self.place.endpoint = self.host
        self.rules = VoiceRules(self.place, loop.time, port=port, endpoint=self.host, **self.options)
        self.session = aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=0))

    def allocate(self):
        return self.place.allocate(self.endpoint)

    async def shutdown(self):
        for gate in self.gates.values():
            gate.set()
        # What the bot sent before its audio may still be on its way. A bot that doesn't read never answers a ping.
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(until(lambda: not any(link.early for link in self.links)), 1)
        for link in self.links:
            self.settle(link)
            link.end(1000)
        processors = (link.processor for link in self.links if link.processor)
        results = await asyncio.gather(*processors, return_exceptions=True)
        self.errors.extend(error for error in results if isinstance(error, Exception))
        if hasattr(self, 'session'):
            await self.session.close()
        if hasattr(self, 'udp'):
            self.udp.close()
        if hasattr(self, 'runner'):
            await self.runner.cleanup()

    async def __aexit__(self, kind, *_):
        # A timeout can cancel the caller again while the reader is still stopping.
        cleanup = asyncio.create_task(self.shutdown())
        cancelled = None
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError as exc:
                cancelled = exc
        cleanup.result()
        if cancelled is not None:
            raise cancelled
        if kind is None:
            assert not self.errors, self.errors
            assert self.place.violations == self.expected, self.place.violations

    def discovery(self, packet, address):
        result = self.rules.udp(packet, address)
        if result and isinstance(result[0], bytes):
            self.asked.set()
            if not self.gates['udp'].is_set():
                self.delayed.append((result[0], address))
                return []
        return result

    def answer(self):
        """Deliver one saved reply from its original host to its original destination."""
        self.deliver(*self.delayed.popleft())

    def deliver(self, packet, address):
        if self.memory:
            self.incoming.put_nowait(packet)
        else:
            self.udp.sendto(packet, address)

    def datagram_received(self, data, addr):
        try:
            if data[:1] != b'\0' and self.owner and self.rules.expects(addr) and self.rules.objection:
                self.owner.objection = self.rules.objection
                self.owner.early.append((data, addr))
                if len(self.owner.early) == 1:
                    task = asyncio.ensure_future(self.judge(self.owner))
                    self.judging.add(task)
                    task.add_done_callback(self.judging.discard)
                return
            for reply in self.discovery(data, addr):
                if isinstance(reply, Close):
                    if self.owner is not None:
                        self.owner.push([reply])
                else:
                    self.deliver(reply, addr)
        except Exception as exc:
            self.errors.append(exc)

    async def judge(self, link):
        """Audio came before SPEAKING with its SSRC. Is that the bot's mistake?

        UDP can overtake the websocket. But the websocket keeps its order: what the bot sent there before the
        audio arrives before its answer to a ping that is sent now. A close by the bot comes last, too.
        """
        try:
            await link.seen()
            self.settle(link)
        except Exception as exc:
            self.errors.append(exc)

    def settle(self, link):
        """SPEAKING would have arrived by now. Refuse the audio that still waits for it."""
        early, link.early = link.early, []
        if not early:
            return
        self.rules.datagrams.extend(packet for packet, _ in early)
        if link.ended.is_set() and not link.left:
            self.rules.dropped.extend(early)  # Nobody knows if SPEAKING was on its way.
        elif self.owner is link:
            link.push(self.rules.reject(4020, link.objection))
        else:
            self.place.violations.append(f'4020 {link.objection}')

    def say(self, packet, *, ssrc=None):
        if (
            not self.owner
            or not self.owner.authenticated
            or self.rules.generation != self.place.generation
            or not self.rules.source
        ):
            raise ValueError('no current voice transport')
        if ssrc is None or self.rules.wanted(ssrc):
            self.deliver(packet, self.rules.source)

    async def connect(self, url, **kwargs):
        await self.gates['open'].wait()
        parsed = urlsplit(url)
        if parsed.netloc != self.place.endpoint or not self.serves(parsed.netloc) or parsed.scheme != 'wss':
            self.place.violations.append('wrong endpoint')
            raise ConnectionResetError('wrong endpoint')
        if self.memory:
            if self.refuse:
                status = self.refuse.popleft()
                if not status:
                    raise ConnectionResetError('refused')
                info = aiohttp.RequestInfo(URL(url), 'GET', CIMultiDictProxy(CIMultiDict()), URL(url))
                raise aiohttp.WSServerHandshakeError(info, (), status=status)
            return self.accept(parse_qs(parsed.query).get('v', [None])[0])
        kwargs.setdefault('max_msg_size', 0)
        return await self.session.ws_connect(parsed._replace(scheme='ws', netloc=self.host).geturl(), **kwargs)

    def accept(self, version):
        try:
            version = int(version)
        except (TypeError, ValueError):
            version = None
        link = Link(self, version)
        self.links.append(link)
        if self.plan:
            link.end(self.plan.popleft())
        return link

    async def serve(self, request):
        try:
            return await self._serve(request)
        except Exception as exc:
            self.errors.append(exc)
            raise

    async def _serve(self, request):
        if self.refuse:
            status = self.refuse.popleft()
            if not status:
                request.transport.abort()
            return web.Response(status=status or 503)
        ws = web.WebSocketResponse(max_msg_size=0, autoping=False)
        await ws.prepare(request)
        link = self.accept(request.query.get('v'))
        link.socket = ws
        writer = asyncio.create_task(link.write(ws))
        try:
            async for message in ws:
                if message.type in (aiohttp.WSMsgType.BINARY, aiohttp.WSMsgType.TEXT):
                    await link.send_str(message.data)
                elif message.type == aiohttp.WSMsgType.PING:
                    await ws.pong(message.data)
                elif message.type == aiohttp.WSMsgType.PONG:
                    link.pongs = max(link.pongs, int(message.data or 0))
        except ConnectionResetError:
            if not link.ended.is_set():
                raise
        finally:
            link.left = not link.ended.is_set() and ws.close_code != 1006
            link.end(ws.close_code or 1000)
            # aiohttp 3.7 wakes the reader before sending the server's close frame.
            if link.close_code is None:
                writer.cancel()
            result = (await asyncio.gather(writer, return_exceptions=True))[0]
            if isinstance(result, Exception) and not isinstance(result, ConnectionResetError):
                self.errors.append(result)
            if link.close_code is None:
                link.close_code = ws.close_code
        return ws


class Call(VoiceServer):
    """Real Guild, ConnectionState and VoiceClient with a controllable main gateway."""

    open = True
    stop_timeout = 30  # Seconds. A thread of the bot that is still running then fails the test.
    _logged_in = True
    session_id = 's1'  # Of the gateway session, as in Placement

    def __init__(self, *, wait_reader=True, **options):
        super().__init__(**options)
        self.wait_reader = wait_reader
        self.gateway_close_code = None
        self._rate_limiter = GatewayRatelimiter()

    async def close(self, *, code=1000):
        self.gateway_close_code = code
        self.open = False

    # It has the library's own limit for sending.
    is_ratelimited: Any = DiscordWebSocket.is_ratelimited
    reserve_send: Any = DiscordWebSocket.reserve_send
    has_reserved_send: Any = DiscordWebSocket.has_reserved_send
    _wait_to_send: Any = DiscordWebSocket._wait_to_send

    def use_up_rate_limit(self, seconds=60.0):
        """The client has sent as much as it may in a minute. It may go on after `seconds`."""
        limiter = self._rate_limiter
        limiter.sent.extend([time.monotonic() - limiter.per + seconds] * limiter.max)

    def deliver(self, packet, address):
        if not self.memory or (len(packet) == DISCOVERY.size and packet.startswith(b'\0\2')):
            return super().deliver(packet, address)
        for callback in tuple(self.reader._callbacks):
            callback(packet)

    async def start(self):
        from discord import VoiceClient
        from discord.gateway import PresenceRatelimiter

        await super().start()
        loop = asyncio.get_running_loop()
        self.pending, self.ops = [], []
        self.hold = False
        self.client: Any = Client(intents=Intents(guilds=True, voice_states=True))
        state = self.client._connection
        self.client.loop = self.client.http.loop = state.loop = loop
        self.client.ws = self
        self._presence_limiter = PresenceRatelimiter(cast(Any, self))
        self.client.http.ws_connect = self.connect
        state.user = ClientUser(state=state, data=cast(Any, payloads.user(self.place.user)))
        channels = [payloads.channel(i, type=2, bitrate=64000, user_limit=0) for i in (100, 101, 102)]
        self.guild: Any = Guild(
            data=cast(Any, payloads.guild(self.place.guild, members=[payloads.member(self.place.user)], channels=channels)),
            state=state,
        )
        state._add_guild(self.guild)
        started = asyncio.Event()
        stopping = self.stopping = threading.Event()

        class ReaderThread(SocketReader):
            def _do_run(self):
                # run() clears any stop sent before this point.
                loop.call_soon_threadsafe(started.set)
                if stopping.is_set():
                    self.stop()
                super()._do_run()

        with patch('discord.voice_state.SocketReader', ReaderThread):
            self.bot: Any = VoiceClient(self.client, self.guild.get_channel(100))
        self.state = self.bot._connection
        self.reader = self.state._socket_reader
        self.tasks = set()

        # wait_for creates separate children on 3.10. Keep them even when their
        # parent has been cancelled or replaced during a move.
        def track(method):
            async def owned(*args, **kwargs):
                if self.stopping.is_set():
                    raise asyncio.CancelledError
                self.tasks.add(asyncio.current_task())
                return await method(*args, **kwargs)

            return owned

        for name in (
            '_inner_connect',
            '_handshake_websocket',
            '_wrap_connect',
            '_poll_voice_ws',
            '_reconnect_until_connected',
        ):
            setattr(self.state, name, track(getattr(self.state, name)))
        if self.wait_reader:
            # A real thread, and the fake clock doesn't expect one.
            with loop.external() if isinstance(loop, FakeClockLoop) else contextlib.nullcontext():
                await started.wait()
        if self.memory:
            original = self.state._connect_websocket

            async def memory_socket(resume):
                ws = await original(resume)
                ws.initial_connection = self.memory_ready
                return ws

            self.state._connect_websocket = memory_socket

    async def memory_ready(self, ready):
        """Substitute only the UDP round trip. WebSocket frames still pass through discord.py."""
        state = self.state
        state.ssrc, state.voice_port, state.endpoint_ip = ready['ssrc'], ready['port'], ready['ip']
        request = DISCOVERY.pack(1, 70, state.ssrc, b'', 0)
        replies = self.discovery(request, (HOST, 12345)) or [await self.incoming.get()]
        assert isinstance(replies[0], bytes)
        _, _, _, ip, state.port = DISCOVERY.unpack(replies[0])
        state.ip = ip.rstrip(b'\0').decode('ascii')
        mode = next(m for m in ready['modes'] if m in state.supported_modes)
        await state.ws.select_protocol(state.ip, state.port, mode)

    async def voice_state(self, guild_id, channel_id, self_mute=False, self_deaf=False):
        await self._wait_to_send('')
        if not self.open:
            raise ConnectionResetError('gateway unavailable')
        self.ops.append(channel_id)
        self.queue(
            self.place.update(dict(guild_id=guild_id, channel_id=channel_id, self_deaf=self_deaf, self_mute=self_mute))
        )
        await self.gates['sent'].wait()

    def queue(self, events):
        for event in events:
            self.pending.append(event)
            if not self.hold:
                asyncio.get_running_loop().call_soon(self.arrive, event)

    def arrive(self, event):
        if event in self.pending:
            self.pending.remove(event)
            name, data = event
            state = self.client._connection
            before = asyncio.all_tasks()
            dispatch = state.parse_voice_state_update if name == STATE else state.parse_voice_server_update
            dispatch(data)
            self.tasks.update(asyncio.all_tasks() - before)

    async def join(self, **kwargs):
        self.client._connection._add_voice_client(self.guild.id, self.bot)
        await self.bot.connect(**{'reconnect': True, 'timeout': 30.0, **kwargs})
        return self.link

    async def shutdown(self):
        if not hasattr(self, 'reader'):
            return await super().shutdown()
        self.pending.clear()
        self.open = False
        for gate in self.gates.values():
            gate.set()
        self.stopping.set()
        try:
            # Let gateway callbacks that already own a coroutine enter it before cancellation.
            await asyncio.sleep(0)
            self.tasks.update(t for t in (self.state._connector, self.state._runner) if t)
            self.tasks.discard(asyncio.current_task())
            for task in self.tasks:
                task.cancel()
            await self.state.disconnect(force=True, wait=False)
            await asyncio.gather(*self.tasks, return_exceptions=True)
            threads = [
                t for t in threading.enumerate() if isinstance(t, VoiceKeepAliveHandler) and t.ws._connection is self.state
            ]
            for thread in threads:
                thread.stop()
            for thread in [self.reader, *threads]:
                await asyncio.get_running_loop().run_in_executor(None, thread.join, self.stop_timeout)
                assert not thread.is_alive(), f'{thread} does not stop'
            assert all(task.done() for task in self.tasks)
        finally:
            await super().shutdown()
