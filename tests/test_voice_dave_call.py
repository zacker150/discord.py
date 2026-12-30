"""Encrypted calls from end to end: a real voice connection, real davey sessions, and a voice server on 127.0.0.1."""

import struct

import pytest

pytest.importorskip('davey')
pytest.importorskip('nacl')

from fake_voice_server import (
    ALICE,
    COMMIT,
    EXECUTE_TRANSITION,
    EXTERNAL_SENDER,
    NEW_DAVEY,
    PREPARE_EPOCH,
    PREPARE_TRANSITION,
    PROPOSALS,
    TRANSITION_READY,
    WELCOME,
    FakeDiscord,
    Group,
    Peer,
    until,
)

pytestmark = pytest.mark.asyncio


def numbered(transition_id, body):
    return struct.pack('>H', transition_id) + body


async def join(discord):
    """Join the encrypted call, up to the bot's first key package."""
    voice = await discord.join()
    group = Group(voice)
    voice.send(EXTERNAL_SENDER, group.mls.sender)
    await voice.settle()
    return voice, group


# --- Joining, following and leaving the group ------------------------------


@pytest.mark.parametrize('transition_id', [0, 7])
async def test_bot_is_heard_after_its_welcome(transition_id):
    async with FakeDiscord() as discord:
        voice, group = await join(discord)
        assert await group.heard() == 'silence'
        assert await group.admit(transition_id)
        assert await group.heard() == 'heard'
        assert discord.bot.dave_ready


@pytest.mark.parametrize('transition_id', [0, 7])
async def test_bot_is_heard_after_its_own_commit(transition_id):
    # The bot was in the call first, and commits Alice.
    async with FakeDiscord() as discord:
        voice, group = await join(discord)
        voice.send(PROPOSALS, group.propose(group.mls.add(0, group.alice.key_package)))
        await voice.settle()
        (frame,) = voice.commits()
        for split in range(1, len(frame)):  # A commit and a welcome, with nothing in between.
            try:
                group.alice.enter(welcome=frame[split:])
                break
            except ValueError:
                pass
        voice.send(COMMIT, numbered(transition_id, frame[:split]))
        if transition_id:
            voice.send(EXECUTE_TRANSITION, {'transition_id': transition_id})
        await voice.settle()
        assert await group.heard() == 'heard'


@pytest.mark.parametrize('first', [0, 1])
async def test_group_is_logged_once_its_keys_are_in_use(caplog, first):
    def logged():
        return [record.args for record in caplog.records if 'group ready' in record.msg]

    async with FakeDiscord() as discord:
        voice, group = await join(discord)
        with caplog.at_level('INFO', logger='discord.voice_state'):
            voice.send(WELCOME, numbered(first, group.add_bot()))
            await voice.settle()
            expected = [(1, group.alice.dave.voice_privacy_code)]
            if first:
                assert logged() == []
                voice.send(EXECUTE_TRANSITION, {'transition_id': first})
                await voice.settle()
            assert logged() == expected

            proposals, commit = group.add_bob()
            voice.send(PROPOSALS, proposals)
            voice.send(COMMIT, numbered(2, commit))
            await voice.settle()
            assert logged() == expected
            group.alice.enter(commit=commit)
            voice.send(EXECUTE_TRANSITION, {'transition_id': 2})
            await voice.settle()
            assert logged() == [*expected, (2, group.alice.dave.voice_privacy_code)]


async def test_bot_stays_heard_through_a_whole_call():
    async with FakeDiscord() as discord:
        voice, group = await join(discord)
        assert await group.admit(1)

        # Bob joins. Everybody uses the old keys until the server executes the transition.
        proposals, commit = group.add_bob()
        voice.send(PROPOSALS, proposals)
        voice.send(COMMIT, numbered(2, commit))
        await voice.settle()
        assert voice.transitions(TRANSITION_READY) == [1, 2]
        # Before 0.2.0, davey switched as soon as it had the commit.
        assert await group.heard() == ('heard' if NEW_DAVEY else 'unreadable')
        group.alice.enter(commit=commit)
        voice.send(EXECUTE_TRANSITION, {'transition_id': 2})
        await voice.settle()
        assert await group.heard() == 'heard'

        # Somebody without DAVE joins, and leaves again.
        voice.send(PREPARE_TRANSITION, {'transition_id': 3, 'protocol_version': 0})
        voice.send(EXECUTE_TRANSITION, {'transition_id': 3})
        await voice.settle()
        assert await group.heard() == 'plaintext'
        voice.send(PREPARE_EPOCH, {'epoch': 1, 'protocol_version': 1})
        await voice.settle()
        assert await group.heard() == 'silence'
        again = Group(voice)
        again.mls = group.mls
        again.alice = Peer(group.mls, ALICE, 100)
        assert await again.admit(4)
        assert await again.heard() == 'heard'

        # Everybody else leaves. There is no key to encrypt with.
        voice.send(PREPARE_EPOCH, {'epoch': 1, 'protocol_version': 1})
        voice.send(PREPARE_TRANSITION, {'transition_id': 0, 'protocol_version': 1})
        await voice.settle()
        assert await again.heard() == 'silence'
