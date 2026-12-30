"""Encrypted calls from end to end: a real voice connection and real davey sessions, on the shared fake of a voice server."""

import asyncio
import json
import struct

import pytest

pytest.importorskip('davey')
pytest.importorskip('nacl')

import davey

from fakes.clock import until
from fakes.voice import (
    COMMIT,
    CONNECT,
    DISCOVERY,
    PROPOSALS,
    TRANSITION_READY,
    Call,
    Group,
    Peer,
)

NEW_DAVEY = hasattr(davey.DaveSession, 'prepare_transition')  # davey 0.2.0 and later
BOB = 11


async def wait(condition):
    await asyncio.wait_for(until(condition), 15)


def numbered(transition_id, body):
    return struct.pack('>H', transition_id) + body


async def join(call):
    """Join the encrypted call, up to the bot's first key package. The group has only Alice so far."""
    link = await call.join()
    await wait(lambda: call.rules.package)
    return link, Group(call.rules)


async def settled(link):
    """Wait until the bot has handled everything, also what the server answered to it."""
    count = None
    while count != len(link.received):
        count = len(link.received)
        await asyncio.wait_for(link.seen(), 15)


async def admit(link, group, transition_id):
    """Alice adds the bot, and the server executes the transition once the bot is ready."""
    link.push(group.admit(transition_id))
    await settled(link)


async def in_group(call, transition_id=1):
    """Join the call and its group."""
    link, group = await join(call)
    link.push(group.start())
    await admit(link, group, transition_id)
    assert call.bot.dave_epoch == group.epoch
    return link, group


def add_bob(call, group):
    """Bob joins. Returns the frames that say so, and Alice's commit, which she hasn't applied yet."""
    proposals = group.propose(add=Peer(group.mls, BOB, 100).key_package)
    commit = group.alice.commit(proposals).commit
    # The bot's own commit comes too late.
    group.proposals.clear()
    group.additions.clear()
    return [call.rules.send(CONNECT, {'user_ids': [str(BOB)]}), call.rules.send(PROPOSALS, proposals)], commit


def script(call, *events):
    """The server sends these without waiting for the bot."""
    call.link.push([frame for op, data in events for frame in call.rules.emit([call.rules.dave.script(op, data)])])


def send_bob(call, group, transition_id):
    """Send what `add_bob` returns. Returns the commit."""
    frames, commit = add_bob(call, group)
    call.link.push(frames)
    script(call, (COMMIT, numbered(transition_id, commit)))
    return commit


async def execute(call):
    """The others are ready too."""
    call.rules.dave.others_ready = True
    call.link.push(call.rules.tick())
    await settled(call.link)


def transitions(link, op):
    """The transitions that the bot named in frames of this kind."""
    frames = [json.loads(raw) for raw in link.received if isinstance(raw, str)]
    return [frame['d']['transition_id'] for frame in frames if frame['op'] == op]


async def udp_arrived(call):
    """Wait for the packets the bot has sent. Another IP discovery goes out after them, and loopback keeps the order."""

    def count():
        return sum(packet[:1] == b'\0' for packet in call.rules.datagrams)

    expected = count() + 1
    call.state.send_packet(DISCOVERY.pack(1, 70, call.rules.ssrc, b'', 0))
    await wait(lambda: count() == expected)


async def heard(call, group, text=b'hello'):
    """What reaches Alice of one frame of the bot: heard, plaintext, unreadable or silence."""
    await settled(call.link)
    frame = b'\xfc' + text
    count = len(call.rules.audio)
    call.bot.send_audio_packet(frame, encode=False)
    await udp_arrived(call)
    audio = call.rules.audio[count:]
    # The server hangs up on plaintext in an encrypted call.
    assert call.link.close_code is None and not call.place.violations
    if not audio:
        return 'silence'
    if audio == [frame]:
        return 'plaintext'
    try:
        return 'heard' if [group.alice.hears(data) for data in audio] == [frame] else 'garbled'
    except ValueError:
        return 'unreadable'


# --- Joining, following and leaving the group ------------------------------


@pytest.mark.parametrize('transition_id', [0, 7])
@pytest.mark.asyncio
async def test_bot_is_heard_after_its_welcome(transition_id):
    async with Call() as call:
        link, group = await join(call)
        assert await heard(call, group) == 'silence'
        link.push(group.start() + group.admit(transition_id))
        assert await heard(call, group) == 'heard'
        assert call.bot.dave_ready


@pytest.mark.parametrize('transition_id', [0, 7])
@pytest.mark.asyncio
async def test_bot_is_heard_after_its_own_commit(transition_id):
    # The bot was in the call first, and commits Alice.
    async with Call() as call:
        link, group = await join(call)
        group.transition_id = transition_id
        link.push(group.start())
        assert await heard(call, group) == 'heard'
        assert len(call.rules.commits) == 1


@pytest.mark.parametrize('first, second', [(0, 2), (1, 2), (1, 0)])
@pytest.mark.asyncio
async def test_group_is_logged_once_its_keys_are_in_use(caplog, first, second):
    def logged():
        return [record.args for record in caplog.records if 'group ready' in record.msg]

    async with Call() as call:
        link, group = await join(call)
        call.rules.dave.others_ready = False
        with caplog.at_level('INFO', logger='discord.voice_state'):
            link.push(group.start())
            await admit(link, group, first)
            expected = [(1, group.alice.dave.voice_privacy_code)]
            if first:
                assert logged() == []
                await execute(call)
                call.rules.dave.others_ready = False
            assert logged() == expected

            commit = send_bob(call, group, second)
            await settled(link)
            group.alice.enter(commit=commit)
            if second:
                assert logged() == expected
                await execute(call)
            assert logged() == [*expected, (2, group.alice.dave.voice_privacy_code)]


@pytest.mark.asyncio
async def test_bot_stays_heard_through_a_whole_call():
    async with Call(legacy=True) as call:
        link, group = await in_group(call)

        # Bob joins. Everybody uses the old keys until the server executes the transition.
        call.rules.dave.others_ready = False
        commit = send_bob(call, group, 2)
        await settled(link)
        assert transitions(link, TRANSITION_READY) == [1, 2]
        # Before 0.2.0, davey switched as soon as it had the commit.
        assert await heard(call, group) == ('heard' if NEW_DAVEY else 'unreadable')
        group.alice.enter(commit=commit)
        await execute(call)
        assert await heard(call, group) == 'heard'

        # Somebody without DAVE joins, and leaves again.
        link.push(call.rules.emit([call.rules.dave.prepare(3, 0)]))
        assert await heard(call, group) == 'plaintext'
        link.push(call.rules.emit([call.rules.dave.prepare_epoch(1)]))
        assert await heard(call, group) == 'silence'
        await admit(link, group, 4)
        assert await heard(call, group) == 'heard'

        # Everybody else leaves. There is no key to encrypt with.
        link.push(call.rules.emit(call.rules.dave.sole()))
        assert await heard(call, group) == 'silence'
