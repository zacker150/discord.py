"""VOICE_LONG=1 selects the larger deterministic budgets. No example database or wall-clock deadlines."""

import asyncio
import json
import math
import os
import struct
from typing import Any

import nacl.secret
import pytest
from hypothesis import given, settings, strategies as st

from fakes.clock import until
from fakes.voice import Call, Close, Frame, HOST, KEY, MODE, Placement, VoiceRules


LONG = os.getenv('VOICE_LONG') == '1'


def budget(short=48, long=1000):
    return settings(max_examples=long if LONG else short, derandomize=True, database=None, deadline=None)


def ready(**options) -> Any:
    p = Placement()
    p.join(100)
    r = VoiceRules(p, **options)
    r.open()
    r.receive(
        Frame(
            0, dict(user_id=p.user, server_id=p.guild, token=p.token, session_id=p.session, max_dave_protocol_version=1)
        ).wire()
    )
    return r


def select(port):
    return Frame(1, dict(protocol='udp', data=dict(address=HOST, port=port, mode=MODE))).wire()


@budget()
@given(st.integers(0, 2**32 - 1), st.integers(1, 65535), st.integers(0, 73), st.integers(1, 255))
def test_discovery(ssrc, port, pos, change):
    r = ready(now=lambda: 0, ssrc=ssrc)
    packet = struct.pack('>HHI66x', 1, 70, ssrc)
    assert r.udp(packet, (HOST, port)) == [struct.pack('>HHI64sH', 2, 70, ssrc, HOST.encode(), port)]
    bad = packet[:pos] + bytes([packet[pos] ^ change]) + packet[pos + 1 :]
    if pos == 0:  # No longer a discovery datagram, and no selected media transport yet.
        assert r.udp(bad, (HOST, port)) == [] and r.dropped == [(bad, (HOST, port))]
        assert r.receive(select(port % 65535 + 1)) == [Close(4020)]
        assert r.violations == ['4020 wrong discovery address']
    else:
        assert r.udp(bad, (HOST, port)) == [Close(4020)]


@budget()
@given(st.lists(st.booleans(), min_size=1, max_size=200), st.data())
def test_buffer(binary, data):
    r = ready(now=lambda: 0)
    messages = []
    for i, is_binary in enumerate(binary):
        seq = i + 1
        if is_binary:
            messages.append(struct.pack('>HB', seq, 25) + b'payload')
            r.send(25, b'payload')
        else:
            messages.append(json.dumps(dict(op=13, d=dict(user_id=str(i + 1)), seq=seq)))
            r.send(13, dict(user_id=str(i + 1)))
    ack = data.draw(st.integers(0, len(binary)))
    evict = data.draw(st.integers(0, len(binary)))
    r.close(4015)
    r.buffer.evict(evict)
    r.open()
    p = r.place
    response = r.receive(Frame(7, dict(server_id=p.guild, session_id=p.session, token=p.token, seq_ack=ack or -1)).wire())
    if ack < evict:
        assert response == [Close(4006)] and not r.authenticated
    else:
        assert response[0] == Frame(9, None)
        assert [frame.wire() for frame in response[1:]] == messages[ack:]


@budget()
@given(st.integers(0, 2**32 - 1), st.integers(0, 2**32 - 1), st.binary(min_size=1), st.integers(0, 15), st.booleans())
def test_audio(nonce, next_nonce, payload, csrc, extension):
    r = ready(now=lambda: 0, legacy=True, peer_version=0)
    r.receive(select(1234))
    r.receive(Frame(5, dict(ssrc=1, delay=0, speaking=5)).wire())
    header = struct.pack('>BBHII', 128 + csrc + 16 * extension, 120, 65535, 2**32 - 1, 1) + bytes(4 * (csrc + extension))
    for i, counter in enumerate([nonce, next_nonce]):
        suffix = struct.pack('>I', counter)
        packet = header + nacl.secret.Aead(KEY).encrypt(payload, header, suffix + bytes(20)).ciphertext + suffix
        if i and counter <= nonce:
            assert r.udp(packet, (HOST, 1234)) == [Close(4020)]
            assert len(r.audio) == len(r.nonces) == 1
            return
        assert r.udp(packet, (HOST, 1234)) == []
        assert r.audio[-1] == payload and r.nonces[-1] == suffix
    assert r.udp(packet, (HOST, 1234)) == [Close(4020)]


@budget()
@given(st.floats(0, 1e10), st.floats(0.0001, 10000), st.integers(), st.integers(1, 65535))
def test_deadlines(start, delay, nonce, tid):
    deadline = start + delay
    if hasattr(math, 'nextafter'):
        before = math.nextafter(deadline, -math.inf)
    else:
        # Python 3.8. Positive finite doubles are ordered by their bit patterns.
        bits = struct.unpack('>Q', struct.pack('>d', deadline))[0]
        before = struct.unpack('>d', struct.pack('>Q', bits - 1))[0]
    now = [start]
    r = ready(now=lambda: now[0], heartbeat_timeout=delay, transition_timeout=delay, legacy=True)
    now[0] = before
    assert r.tick() == []
    assert r.receive(Frame(3, dict(t=nonce, seq_ack=-1)).wire()) == [Frame(6, dict(t=nonce))]
    assert r.tick() == []
    now[0] += delay
    assert r.tick() == [Close(4009)]
    now[0] = start
    r = ready(now=lambda: now[0], transition_timeout=delay, legacy=True)
    r.dave.prepare(tid, 0)
    now[0] = before
    assert r.tick() == []
    now[0] = start + delay
    assert r.tick() == [Frame(22, dict(transition_id=tid), 1)]


atoms = st.one_of(st.none(), st.integers(), st.text(), st.booleans(), st.floats())
body = st.one_of(
    atoms,
    st.lists(atoms),
    st.dictionaries(st.sampled_from(['op', 'ssrc', 't', 'data', 'seq_ack', 'transition_id', 'mode']), atoms),
)


@budget()
@given(
    st.one_of(
        st.binary(),
        st.text(),
        st.builds(lambda op, d: json.dumps(dict(op=op, d=d)), st.sampled_from([0, 1, 3, 5, 7, 15, 23, 31]), body),
    )
)
def test_malformed(raw):
    r = ready(now=lambda: 0)
    r.receive(select(5555))
    replies = r.receive(raw)
    if r.closed is not None:
        assert replies == [Close(r.closed)] and r.violations
        assert not r.authenticated
    else:
        assert not r.violations
    if isinstance(raw, bytes):
        r = ready(now=lambda: 0)
        r.udp(raw, (HOST, 1234))
        assert not r.audio


@budget()
@given(st.lists(st.tuples(st.integers(1, 2**64 - 1), st.booleans(), st.booleans(), st.booleans()), min_size=1))
def test_placements(actions):
    p = Placement()
    issued = set()
    for channel, reverse, full, override in actions:
        old = (p.channel, p.session, p.token)
        p.state_first = not reverse
        events = p.join(channel, full=full, move_members=override)
        if full and not override:
            assert not events and old == (p.channel, p.session, p.token)
        elif str(channel) != old[0]:
            # A move by request keeps the token, a join gets a new one. The session ID stays.
            assert (p.token == old[2]) == (old[0] is not None) and p.session == old[1]
            assert p.endpoint not in issued
            issued.add(p.endpoint)
            assert len(events) == 2 and events[int(reverse)][1]['channel_id'] == str(channel)
            assert events[int(not reverse)][1]['token'] == p.token


async def exchange(memory, reverse, nonce, port):
    async with Call(memory=memory, sees_port=port, place=Placement(state_first=not reverse)) as call:
        link = await call.join()
        await call.state.ws.send_as_json({'op': 3, 'd': dict(t=nonce, seq_ack=-1)})
        await asyncio.wait_for(until(lambda: any(f.op == 6 and f.data['t'] == nonce for f in link.sent)), 10)
        assert call.bot.is_connected() and call.rules.speaking == [0]
        assert not call.place.violations and call.rules.chosen is not None
        return (
            [(f.op, f.data if f.op != 2 else f.data['modes']) for f in link.sent if f.op != 6 or f.data['t'] == nonce],
            call.rules.chosen,
            call.rules.datagrams[0],
            call.rules.dave.version,
        )


@pytest.mark.asyncio
@budget(4, 32)
@given(st.lists(st.tuples(st.booleans(), st.integers(0, 2**63 - 1), st.integers(1, 65535)), min_size=2, max_size=6))
async def test_real_clients(cases):
    traces = await asyncio.gather(*(exchange(memory, *case) for case in cases for memory in (True, False)))
    for (reverse, nonce, port), left, right in zip(cases, traces[::2], traces[1::2]):
        assert left == right
        assert left[0][-1] == (6, {'t': nonce}) and left[1]['port'] == port and left[3] == 1
