"""A second davey participant and the MLS wire helpers used by local voice tests."""

import hashlib
import struct

import davey

BOT = 42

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
