"""Discord's side of one voice connection. See specs/fakes-voice for the wire contract and choices."""

from __future__ import annotations

import asyncio
import collections
import hashlib
import ipaddress
import json
import socket
import struct
from dataclasses import dataclass
from typing import Any, Optional, cast
from urllib.parse import parse_qs, urlsplit

import aiohttp
import davey
import nacl.bindings
import nacl.exceptions
import nacl.secret
from aiohttp import web
from discord import Client, Guild, Intents
from discord.user import ClientUser

from . import payloads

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
STATE, SERVER = 'VOICE_STATE_UPDATE', 'VOICE_SERVER_UPDATE'
# Only these four codes have specific reconnect instructions besides 4006.
ADVICE = dict.fromkeys([4001, 4002, 4003, 4004, 4005, 4009, 4011, 4012, 4016, 4017, 4020], 'unspecified')
ADVICE.update({4006: 'new session', 4014: 'stop', 4015: 'resume', 4021: 'stop', 4022: 'stop'})


@dataclass(frozen=True)
class Close:
    code: int


@dataclass(frozen=True)
class Frame:
    op: int
    data: Any
    seq: Optional[int] = None

    def wire(self):
        if isinstance(self.data, bytes):
            prefix = b'' if self.seq is None else struct.pack('>H', self.seq)
            return prefix + bytes([self.op]) + self.data
        body = {'op': self.op, 'd': self.data}
        if self.seq is not None:
            body['seq'] = self.seq
        return json.dumps(body)


class Placement:
    """Feed update the data of main gateway opcode 4. Dispatch each returned (name, data) pair."""

    def __init__(self, endpoint=HOST, *, guild=1, user=BOT, state_first=True, repeat_pair=False):
        self.endpoint, self.guild, self.user = endpoint, str(guild), str(user)
        self.state_first, self.repeat_pair = state_first, repeat_pair
        self.channel = None
        self.generation = 0
        self.violations = []
        self.session = ''

    @property
    def token(self):
        return f't{self.generation}'

    def allocate(self, endpoint):
        self.generation += 1
        self.endpoint = endpoint
        body = dict(guild_id=self.guild, token=self.token, endpoint=endpoint)
        payloads.validate('voice_server_update', body)
        return SERVER, body

    def update(self, data, *, full=False, move_members=False):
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
        changed = channel != self.channel
        self.channel = channel
        if channel is not None and (changed or self.repeat_pair):
            self.session = f's{self.generation + 1}'
        state = payloads.voice_state(
            self.user,
            guild_id=self.guild,
            channel_id=channel,
            session_id=self.session,
            self_mute=data['self_mute'],
            self_deaf=data['self_deaf'],
        )
        events: list = [(STATE, state)]
        if channel is None:
            self.generation += 1
        elif changed or self.repeat_pair:
            events.append(self.allocate(self.endpoint))
            if not self.state_first:
                events.reverse()
        return events

    def join(self, channel, *, self_mute=False, self_deaf=False, **options):
        return self.update(
            dict(guild_id=self.guild, channel_id=channel, self_mute=self_mute, self_deaf=self_deaf), **options
        )


def snowflake(value):
    return (
        type(value) in (str, int)
        and str(value).isascii()
        and str(value).isdigit()
        and len(str(value)) <= 20
        and 0 < int(value) < 2**64
    )


class Buffer:
    """Absolute positions internally. Only the wire counter wraps. Eviction is explicit."""

    def __init__(self, *, first=1, newest=True):
        self.first, self.newest = first, newest
        self.sent = self.floor = self.acked = 0
        self.history = collections.deque()

    def send(self, op, data):
        item = Frame(op, data, (self.first + self.sent) % 65536)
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
            absolute = 1 + (seq - self.first) % 65536
            if self.newest:
                absolute += ((self.sent - absolute) // 65536) * 65536
            else:
                absolute += max(0, (self.acked - absolute + 65535) // 65536) * 65536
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
        self.epoch = 0
        self.pending = None
        self.preparing = version
        self.others_ready = True
        self.ready = False
        self.readd = False

    def prepare_epoch(self, epoch, version=1):
        if epoch < 1 or version != 1 or self.pending is not None:
            raise ValueError('invalid epoch preparation')
        self.preparing = version
        if epoch == 1:
            self.epoch = 0
        return Frame(EPOCH, dict(epoch=epoch, protocol_version=version))

    def prepare(self, tid, version, *, op=PREPARE, message=b''):
        if self.pending is not None or type(tid) is not int or not 0 <= tid < 65536:
            raise ValueError('overlapping transition or invalid ID')
        if version not in (0, 1) or (not version and not self.allow_legacy):
            raise ValueError('unsupported DAVE version')
        if op == PREPARE:
            frame = Frame(op, dict(protocol_version=version, transition_id=tid))
        elif op in (WELCOME, COMMIT) and message:
            frame = Frame(op, struct.pack('>H', tid) + message)
        else:
            raise ValueError('missing commit or welcome')
        self.pending = tid
        self.operation, self.preparing = op, version
        self.started = self.now()
        self.ready = False
        if tid == 0:
            self.execute()
        return frame

    def sole(self):
        return [self.prepare_epoch(1), self.prepare(0, 1)]

    def execute(self):
        if self.pending is None:
            raise ValueError('no transition')
        tid, self.pending = self.pending, None
        self.version = self.preparing
        if self.operation in (WELCOME, COMMIT):
            self.epoch += 1
            self.readd = False
        if not self.version:
            self.epoch = 0
        return [Frame(EXECUTE, dict(transition_id=tid))] if tid else []

    def advance(self, *, expired=False):
        if self.pending is not None and (
            expired
            or (self.ready and self.others_ready)
            or (self.timeout is not None and self.now() >= self.started + self.timeout)
        ):
            return self.execute()
        return []

    def answer(self, op, tid):
        if type(tid) is not int or tid != self.pending:
            raise ValueError('unannounced transition')
        if op == INVALID and self.operation in (WELCOME, COMMIT):
            self.pending = None
            self.readd = True
            return []
        if op != TRANSITION_READY:
            raise ValueError('unexpected transition reply')
        self.ready = True
        return self.advance()


class VoiceRules:
    """A session can span several sockets. The caller chooses when to open, drop, evict or expire."""

    def __init__(
        self,
        place,
        now,
        *,
        port=5000,
        ssrc=1,
        interval=41250,
        aes=False,
        legacy=False,
        peer_version=1,
        sees_port=None,
        invalid_ssrc=4020,
        bad_version=4020,
        missed=4006,
        heartbeat_timeout=None,
        transition_timeout=None,
        strict_padding=True,
        require_speaking=True,
        contiguous_nonce=True,
        first_seq=1,
    ):
        self.place, self.now, self.port, self.ssrc = place, now, port, ssrc
        self.contiguous_nonce = contiguous_nonce
        self.interval, self.legacy, self.peer_version = interval, legacy, peer_version
        self.modes = [AES, MODE] if aes else [MODE]
        self.sees_port, self.invalid_ssrc, self.bad_version = sees_port, invalid_ssrc, bad_version
        self.missed, self.heartbeat_timeout, self.transition_timeout = missed, heartbeat_timeout, transition_timeout
        self.strict_padding, self.require_speaking, self.first_seq = strict_padding, require_speaking, first_seq
        self.violations = place.violations
        self.received, self.datagrams, self.audio, self.nonces = [], [], [], []
        self.used_packages = set()
        self.generation = None
        self.authenticated = False
        self.closed = None
        self.version = 8
        self._reset(0)

    def _reset(self, version):
        self.last_nonce = None
        self.buffer = Buffer(first=self.first_seq)
        self.mode = self.discovered = self.chosen = self.package = None
        self.speaking, self.wants, self.commits = [], {}, []
        self.dave = Transitions(self.now, version, timeout=self.transition_timeout, allow_legacy=self.legacy)
        self.group = None

    def open(self, version=8):
        self.authenticated, self.closed = False, None
        if type(version) is not int or version < 4:
            return self.reject(self.bad_version, 'missing or discontinued gateway version')
        self.version = min(version, 8)
        self.last_beat = self.now()
        return [Frame(HELLO, dict(v=self.version, heartbeat_interval=self.interval))]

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
        if self.version < 8 and not isinstance(data, bytes):
            return Frame(op, data)
        return self.buffer.send(op, data)

    def emit(self, frames):
        return [self.send(f.op, f.data) for f in frames]

    def tick(self):
        if self.closed is not None:
            return []
        if self.heartbeat_timeout is not None and self.now() >= self.last_beat + self.heartbeat_timeout:
            return self.close(4009)
        return self.emit(self.dave.advance())

    def receive(self, raw):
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
                if any(
                    (k != 'any' and (not snowflake(k) or int(k) >= 2**32)) or type(v) is not int or not 0 <= v <= 100
                    for k, v in data.items()
                ):
                    raise ValueError('invalid sink map')
                self.wants = data
                return []
            if self.mode is None:
                raise ValueError('select protocol first')
            if op == SPEAKING:
                mask = data['speaking']
                if type(mask) is not int or not 0 <= mask <= 7 or type(data['delay']) is not int or data['delay'] != 0:
                    raise ValueError('invalid speaking flags or delay')
                if type(data['ssrc']) is not int or data['ssrc'] != self.ssrc:
                    return self.reject(self.invalid_ssrc, 'wrong SSRC')
                self.speaking.append(mask)
                return []
            if op in (TRANSITION_READY, INVALID):
                return self.emit(self.dave.answer(op, data['transition_id']))
            if op == PACKAGE:
                # The whitepaper specifies MLSMessage. davey sends its KeyPackage body.
                if data.startswith(b'\0\1\0\5'):
                    data = data[4:]
                if not self.dave.preparing or data in self.used_packages or (self.dave.epoch and not self.dave.readd):
                    raise ValueError('unexpected or reused key package')
                validate_package(data, int(self.place.user))
                self.package = data
                return []
            if op == COMMIT_WELCOME and self.group is not None:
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
        if not p.endpoint or not p.channel or data['session_id'] != p.session:
            return self.reject(4006, 'unknown session or unavailable server')
        if data['token'] != p.token or (op == IDENTIFY and data['user_id'] != p.user):
            return self.reject(4004, 'incorrect token or user')
        if op == RESUME:
            if self.generation != p.generation:
                return self.reject(4006, 'no session to resume')
            replay = []
            if self.version >= 8:
                ack = data.get('seq_ack', -1)
                try:
                    self.buffer.acknowledge(ack)
                except ValueError:
                    return self.reject(4006, 'invalid resume sequence')
                replay = self.buffer.replay()
                if replay is None:
                    return self.close(self.missed)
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
        if self.discovered and self.discovered != (address, port):
            raise ValueError('wrong discovery address')
        self.mode, self.chosen = mode, chosen
        return [Frame(SESSION_DESCRIPTION, dict(mode=mode, secret_key=list(KEY), dave_protocol_version=self.dave.version))]

    def wanted(self, ssrc):
        return self.wants.get(str(ssrc), self.wants.get('any', 100)) > 0

    def udp(self, packet, address):
        """Return a discovery response, a close, or nothing for an accepted audio packet."""
        self.datagrams.append(packet)
        if not self.authenticated or self.generation != self.place.generation:
            return self.reject(4003, 'UDP without a current session')
        if packet[:1] == b'\0':
            if len(packet) != DISCOVERY.size:
                return self.reject(4020, 'bad discovery length')
            kind, size, ssrc, padding, port = DISCOVERY.unpack(packet)
            if (kind, size, ssrc) != (1, 70, self.ssrc) or (self.strict_padding and (any(padding) or port)):
                return self.reject(4020, 'bad discovery fields')
            ip, source = address
            self.discovered = ip, self.sees_port if self.sees_port is not None else source
            return [DISCOVERY.pack(2, 70, self.ssrc, ip.encode('ascii'), self.discovered[1])]
        if not self.speaking or (self.require_speaking and not self.speaking[-1]):
            return self.reject(self.invalid_ssrc, 'audio before speaking')
        if (
            len(packet) < 32
            or packet[0] >> 6 != 2
            or packet[1] != 120
            or struct.unpack_from('>I', packet, 8)[0] != self.ssrc
        ):
            return self.reject(self.invalid_ssrc, 'invalid RTP header')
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
        if self.contiguous_nonce and self.last_nonce is not None and counter != (self.last_nonce + 1) % 2**32:
            return self.reject(4020, 'non-incrementing nonce')
        self.last_nonce = counter
        self.nonces.append(nonce)
        self.audio.append(frame)
        return []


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
        self.private = int.from_bytes(davey.generate_p256_keypair().private, 'big')
        point = _times(self.private)
        assert point
        x, y = point
        public = b'\x04' + x.to_bytes(32, 'big') + y.to_bytes(32, 'big')
        self.sender = vec(public) + struct.pack('>H', 1) + vec(b'\x00\x01\x01\x00')

    def _sign(self, data):
        digest = int.from_bytes(hashlib.sha256(data).digest(), 'big')
        k = int.from_bytes(davey.generate_p256_keypair().private, 'big')
        point = _times(k)
        assert point
        r = point[0] % N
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
        if welcome:
            self.dave.process_welcome(welcome)
        else:
            assert commit
            self.dave.process_commit(commit)
        if hasattr(self.dave, 'prepare_transition'):
            getattr(self.dave, 'prepare_transition')(0, 1)

    def hears(self, frame, speaker=BOT):
        return self.dave.decrypt(speaker, davey.MediaType.audio, frame)


class Reader:
    """MLS vectors use one, two or four length bytes (RFC 9420 section 2.1.2)."""

    def __init__(self, data):
        self.data = data
        self.pos = 0

    def take(self, n):
        result = self.data[self.pos : self.pos + n]
        if len(result) != n:
            raise ValueError('truncated MLS data')
        self.pos += n
        return result

    def number(self, n):
        return int.from_bytes(self.take(n), 'big')

    def vector(self):
        lead = self.number(1)
        width = 1 << (lead >> 6)
        if width == 8:
            raise ValueError('reserved vector length')
        n = int.from_bytes(bytes([lead & 63]) + self.take(width - 1), 'big')
        if (width == 2 and n < 64) or (width == 4 and n < 16384):
            raise ValueError('non-minimal vector')
        return self.take(n)

    def end(self):
        if self.pos != len(self.data):
            raise ValueError('trailing MLS data')


def validate_package(data, user):
    """Both davey versions send a bare KeyPackage with a basic credential."""
    r = Reader(data)
    if r.take(4) != b'\0\1\0\2':
        raise ValueError('unexpected MLS version or suite')
    r.vector()  # init key
    r.vector()  # leaf encryption key
    public = r.vector()
    if r.number(2) != 1 or r.vector() != struct.pack('>Q', user):
        raise ValueError('wrong key package identity')
    for _ in range(5):
        r.vector()  # capabilities
    if r.take(17) != b'\1' + bytes(8) + b'\xff' * 8:
        raise ValueError('wrong package lifetime')
    if r.vector():
        raise ValueError('unexpected leaf extensions')
    r.vector()  # leaf signature
    r.vector()  # package extensions
    signed = vec(b'MLS 1.0 KeyPackageTBS') + vec(data[: r.pos])
    signature = Reader(r.vector())
    r.end()
    if len(public) != 65 or public[0] != 4 or signature.number(1) != 48 or signature.number(1) != len(signature.data) - 2:
        raise ValueError('bad signature format')
    x, y = struct.unpack('>32s32s', public[1:])
    point = int.from_bytes(x, 'big'), int.from_bytes(y, 'big')
    x, y = point
    b = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
    if x >= P or y >= P or (y * y - x**3 + 3 * x - b) % P:
        raise ValueError('bad signature key')

    def integer():
        if signature.number(1) != 2:
            raise ValueError('bad signature integer')
        value = signature.number(signature.number(1))
        if not 0 < value < N:
            raise ValueError('bad signature scalar')
        return value

    first, second = integer(), integer()
    signature.end()
    digest = int.from_bytes(hashlib.sha256(signed).digest(), 'big')
    inverse = pow(second, -1, N)
    result = _add(_times(digest * inverse % N), _times(first * inverse % N, point))
    if not result or result[0] % N != first:
        raise ValueError('invalid key package signature')


def reference(kind, value):
    return hashlib.sha256(vec(b'MLS 1.0 ' + kind + b' Reference') + vec(value)).digest()


class Group:
    """An MLS group with a real second participant. The test schedules the arrival of Alice's commit."""

    def __init__(self, rules):
        self.rules = rules
        channel = int(rules.place.channel)
        self.mls = Mls(channel)
        self.alice = Peer(self.mls, ALICE, channel)
        self.epoch = 0
        self.proposals = {}
        self.additions = {}
        self.transition_id = 1
        self.bot_leaf = 1
        rules.group = self

    def start(self):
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
        del self.proposals[ref]
        self.additions.pop(ref, None)
        return self.rules.send(PROPOSALS, b'\1' + vec(vec(ref)))

    def admit(self, tid, *, corrupt=False):
        """Alice wins. A single commit can remove and re-add the bot."""
        r = self.rules
        if not r.package:
            raise ValueError('no new package')
        proposals = self.propose(add=r.package, remove=self.bot_leaf if r.dave.readd else None)
        result = self.alice.commit(proposals)
        assert result and result.welcome
        self.alice.enter(commit=result.commit)
        r.used_packages.add(r.package)
        r.package = None
        self._won()
        r.dave.epoch = self.epoch - 1
        message = b'invalid' if corrupt else result.welcome
        return r.emit([r.dave.prepare(tid, 1, op=WELCOME, message=message)])

    def _won(self):
        self.epoch += 1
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
        frame = self.rules.dave.prepare(self.transition_id, 1, op=COMMIT, message=commit)
        self.rules.commits.append(data)
        if self.rules.package:
            self.rules.used_packages.add(self.rules.package)
            self.rules.package = None
        self.bot_leaf = leaf
        self._won()
        return self.rules.emit([frame])


class Link:
    """Queue the same replies for aiohttp and the in-memory client socket."""

    def __init__(self, server, version):
        self.server = server
        self.rules = server.rules
        self.outbox = asyncio.Queue()
        self.close_code = None
        self.received = []
        self.sent = []
        self.push(self.rules.open(version))

    def push(self, frames):
        for frame in frames:
            if isinstance(frame, Frame) and self.server.loss[frame.op]:
                self.server.loss[frame.op] -= 1
                continue
            self.outbox.put_nowait(frame)

    def end(self, code):
        self.push(self.rules.close(code))

    async def send_str(self, raw):
        self.received.append(raw)
        if self is not self.server.links[-1]:
            raise ConnectionResetError('replaced voice socket')
        self.push(self.rules.receive(raw))

    send_bytes = send_str

    async def next_frame(self):
        frame = await self.outbox.get()
        if isinstance(frame, Frame):
            if frame.op == SESSION_DESCRIPTION:
                await self.server.gates['handshake'].wait()
            await self.server.gates[frame.op].wait()
        else:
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
            self.close_code = code
            self.push([Close(code)])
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
        self.gates = collections.defaultdict(open_gate)
        self.loss = collections.Counter()
        self.links, self.plan = [], collections.deque()
        self.expected = []
        self.address = None
        self.asked = asyncio.Event()
        self.errors = []

    @property
    def link(self):
        return self.links[-1]

    async def __aenter__(self):
        loop = asyncio.get_running_loop()
        port = 5000
        if not self.memory:
            self.udp, _ = await loop.create_datagram_endpoint(lambda: self, local_addr=(HOST, 0), family=socket.AF_INET)
            port = self.udp.get_extra_info('sockname')[1]
            app = web.Application()
            app.router.add_get('/', self.serve)
            self.runner = web.AppRunner(app)
            await self.runner.setup()
            listener = socket.socket()
            listener.bind((HOST, 0))
            await web.SockSite(self.runner, listener).start()
            self.place.endpoint = f'{HOST}:{listener.getsockname()[1]}'
        self.rules = VoiceRules(self.place, loop.time, port=port, **self.options)
        self.session = aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=0))
        return self

    async def __aexit__(self, kind, *_):
        for gate in self.gates.values():
            gate.set()
        await self.session.close()
        if not self.memory:
            self.udp.close()
            await self.runner.cleanup()
        if kind is None:
            assert not self.errors, self.errors
            assert self.place.violations == self.expected, self.place.violations

    def discovery(self, packet, address):
        self.address = address
        result = self.rules.udp(packet, address)
        self.asked.set()
        if self.loss['udp']:
            self.loss['udp'] -= 1
            return []
        return result

    def datagram_received(self, data, addr):
        for reply in self.discovery(data, addr):
            if isinstance(reply, Close):
                self.link.push([reply])
            else:
                self.udp.sendto(reply, addr)

    def say(self, packet, *, ssrc=None):
        if ssrc is None or self.rules.wanted(ssrc):
            self.udp.sendto(packet, self.address)

    async def connect(self, url, **kwargs):
        await self.gates['open'].wait()
        parsed = urlsplit(url)
        if parsed.netloc != self.place.endpoint or parsed.scheme != 'wss':
            self.place.violations.append('wrong endpoint')
            raise ConnectionResetError('wrong endpoint')
        if self.plan and isinstance(self.plan[0], BaseException):
            raise self.plan.popleft()
        if self.memory:
            return self.accept(parse_qs(parsed.query).get('v', [None])[0])
        kwargs.setdefault('max_msg_size', 0)
        return await self.session.ws_connect(parsed._replace(scheme='ws').geturl(), **kwargs)

    def accept(self, version):
        try:
            version = int(version)
        except (TypeError, ValueError):
            version = None
        link = Link(self, version)
        self.links.append(link)
        if self.plan:
            code = self.plan.popleft()
            if code is not None:
                link.end(code)
        return link

    async def serve(self, request):
        ws = web.WebSocketResponse(max_msg_size=0)
        await ws.prepare(request)
        link = self.accept(request.query.get('v'))
        writer = asyncio.create_task(link.write(ws))
        try:
            async for message in ws:
                if message.type in (aiohttp.WSMsgType.BINARY, aiohttp.WSMsgType.TEXT):
                    await link.send_str(message.data)
        except ConnectionResetError:
            pass
        finally:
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

    async def __aenter__(self):
        from discord import VoiceClient

        await super().__aenter__()
        loop = asyncio.get_running_loop()
        self.pending, self.ops = [], []
        self.hold = self.full = self.gateway_down = False
        self.latency = lambda name: 0.0
        self.timers = []
        self.client: Any = Client(intents=Intents(guilds=True, voice_states=True))
        state = self.client._connection
        self.client.loop = self.client.http.loop = state.loop = loop
        self.client.ws = self
        self.client.http.ws_connect = self.connect
        state.user = ClientUser(state=state, data=cast(Any, payloads.user(self.place.user)))
        channels = [payloads.channel(i, type=2, bitrate=64000, user_limit=0) for i in (100, 101)]
        self.guild: Any = Guild(
            data=cast(Any, payloads.guild(self.place.guild, members=[payloads.member(self.place.user)], channels=channels)),
            state=state,
        )
        state._add_guild(self.guild)
        self.bot: Any = VoiceClient(self.client, self.guild.get_channel(100))
        self.state = self.bot._connection
        self.reader = self.state._socket_reader
        while self.reader._idle_paused:
            await asyncio.sleep(0)
        if self.memory:
            original = self.state._connect_websocket

            async def memory_socket(resume):
                ws = await original(resume)
                ws.initial_connection = self.memory_ready
                return ws

            self.state._connect_websocket = memory_socket
        return self

    async def memory_ready(self, ready):
        """Substitute only the UDP round trip. WebSocket frames still pass through discord.py."""
        state = self.state
        state.ssrc, state.voice_port, state.endpoint_ip = ready['ssrc'], ready['port'], ready['ip']
        request = DISCOVERY.pack(1, 70, state.ssrc, b'', 0)
        while True:
            replies = self.discovery(request, (HOST, 12345))
            if replies:
                break
            await asyncio.sleep(1)
        assert isinstance(replies[0], bytes)
        _, _, _, ip, state.port = DISCOVERY.unpack(replies[0])
        state.ip = ip.rstrip(b'\0').decode('ascii')
        mode = next(m for m in ready['modes'] if m in state.supported_modes)
        await state.ws.select_protocol(state.ip, state.port, mode)

    async def voice_state(self, guild_id, channel_id, self_mute=False, self_deaf=False):
        if self.gateway_down:
            raise ConnectionResetError('gateway unavailable')
        self.ops.append(channel_id)
        self.queue(
            self.place.update(
                dict(guild_id=guild_id, channel_id=channel_id, self_deaf=self_deaf, self_mute=self_mute), full=self.full
            )
        )
        await self.gates['sent'].wait()

    def queue(self, events):
        for event in events:
            if self.loss[event[0]]:
                self.loss[event[0]] -= 1
                continue
            self.pending.append(event)
            if not self.hold:
                self.timers.append(asyncio.get_running_loop().call_later(self.latency(event[0]), self.arrive, event))

    def arrive(self, event):
        if event in self.pending:
            self.pending.remove(event)
            name, data = event
            state = self.client._connection
            if name == STATE:
                state.parse_voice_state_update(data)
            else:
                state.parse_voice_server_update(data)

    async def join(self, **kwargs):
        self.client._connection._add_voice_client(self.guild.id, self.bot)
        await self.bot.connect(**{'reconnect': True, 'timeout': 30.0, **kwargs})
        return self.link

    async def __aexit__(self, kind, *args):
        for timer in self.timers:
            timer.cancel()
        self.gateway_down = True
        for gate in self.gates.values():
            gate.set()
        try:
            active = [task for task in (self.state._connector, self.state._runner) if task and not task.done()]
            for task in active:
                task.cancel()
            # A completed receive can swallow cancellation in asyncio.wait_for on 3.10.
            # Close its socket before waiting for the poller.
            await self.state.disconnect(force=True, wait=False)
            await asyncio.gather(*active, return_exceptions=True)
            await asyncio.get_running_loop().run_in_executor(None, self.reader.join)
            assert not self.reader.is_alive()
        finally:
            await super().__aexit__(kind, *args)
