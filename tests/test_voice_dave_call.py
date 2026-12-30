"""Encrypted calls from end to end: a real voice connection, real davey sessions, and a voice server on 127.0.0.1."""

import asyncio
import struct
import threading
import types

import pytest

pytest.importorskip('davey')
pytest.importorskip('nacl')

from discord import voice_state
from discord.player import AudioSource
from fake_voice_server import (
    ALICE,
    BOB,
    COMMIT,
    EXECUTE_TRANSITION,
    EXTERNAL_SENDER,
    INVALID,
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


# --- Proposals for a group that the bot isn't in ---------------------------


async def test_proposals_for_the_group_it_left_keep_the_key_package():
    async with FakeDiscord() as discord:
        voice, group = await join(discord)
        voice.send(WELCOME, numbered(1, group.add_bot()[:-1]))  # Damaged
        proposals, _ = group.add_bob()
        voice.send(PROPOSALS, proposals)
        await voice.settle()
        assert voice.transitions(INVALID) == [1]
        assert len(voice.key_packages()) == 2  # The first, and one after the damaged welcome.


async def test_proposals_it_can_use_still_count_after_some_it_cannot():
    async with FakeDiscord() as discord:
        voice, group = await join(discord)
        voice.send(PROPOSALS, group.propose(group.mls.add(5, Peer(group.mls, BOB, 100).key_package)))
        voice.send(PROPOSALS, group.propose(group.mls.add(0, group.alice.key_package)))
        await voice.settle()
        assert len(voice.commits()) == 1
        assert len(voice.key_packages()) == 1


class BusyServer:
    """Adds the bot again and again until it's in, while frames take `LATENCY` seconds each way.

    A key package that comes while an older one is being committed waits until that is done. The protocol text allows that.
    """

    LATENCY = 0.02

    def __init__(self, group, commit_time):
        self.voice, self.group, self.commit_time = group.voice, group, commit_time
        self.read = len(self.voice.received)
        self.newest, self.busy, self.welcomes = None, False, 0

    def later(self, delay, call, *args):
        asyncio.get_running_loop().call_later(delay, call, *args)

    async def run(self):
        while True:
            for frame in self.voice.received[self.read :]:
                self.read += 1
                self.later(self.LATENCY, self.receive, frame)
            await asyncio.sleep(0.001)

    def receive(self, frame):
        if isinstance(frame, tuple) and frame[0] == 26:
            self.newest = frame[1]
            self.start()

    def start(self):
        if self.newest and not self.busy:
            package, self.newest, self.busy = self.newest, None, True
            self.later(self.commit_time, self.add_bot, package)

    def add_bot(self, package, damage=False):
        group, mls = self.group, self.group.mls
        remove = [mls.remove(group.epoch, 1)] if group.bot_is_in else []
        result = group.alice.commit(group.propose(*remove, mls.add(group.epoch, package)))
        group.alice.enter(commit=result.commit)
        group.epoch, group.bot_is_in, self.busy = group.epoch + 1, True, False
        self.welcomes += 1
        welcome = numbered(self.welcomes, result.welcome[:-1] if damage else result.welcome)
        self.later(self.LATENCY, self.voice.send, WELCOME, welcome)
        self.start()

    def bob_joins(self):
        """His proposals and commit are on their way to the bot when it reports the damaged welcome."""
        proposals, commit = self.group.add_bob()
        self.busy = True
        self.later(self.LATENCY, self.voice.send, PROPOSALS, proposals)
        self.later(self.commit_time, self.bob_joined, commit)

    def bob_joined(self, commit):
        self.group.alice.enter(commit=commit)
        self.group.epoch += 1
        self.busy = False
        self.start()


@pytest.mark.parametrize('commit_time', [0.5, 1])
async def test_bot_and_server_stop_missing_each_other(commit_time):
    # One damaged welcome while Bob joins. If the bot answers his proposals with another key package, it makes the
    # welcome for the one before useless, and so on.
    async with FakeDiscord() as discord:
        voice, group = await join(discord)
        server = BusyServer(group, commit_time * BusyServer.LATENCY)
        server.add_bot(voice.key_packages()[0], damage=True)
        server.bob_joins()
        running = asyncio.ensure_future(server.run())
        joined = await until(lambda: discord.bot.dave_epoch == group.epoch)
        running.cancel()
        assert joined, f'{server.welcomes} welcomes, {len(voice.transitions(INVALID))} refused'
        assert server.welcomes == 2


# --- The external sender ---------------------------------------------------


async def test_sender_that_comes_before_the_call_is_encrypted():
    async with FakeDiscord(version=0) as discord:
        voice, group = await join(discord)
        assert await group.heard() == 'plaintext'
        voice.send(PREPARE_EPOCH, {'epoch': 1, 'protocol_version': 1})
        await voice.settle()
        assert await group.admit(1)
        assert discord.bot.dave_epoch == group.epoch


async def test_sender_that_changes_while_the_bot_is_in_a_group():
    # davey refuses it until the group is gone.
    async with FakeDiscord() as discord:
        voice, group = await join(discord)
        assert await group.admit(1)
        other = Group(voice)
        voice.send(EXTERNAL_SENDER, other.mls.sender)
        voice.send(PREPARE_EPOCH, {'epoch': 1, 'protocol_version': 1})
        await voice.settle()
        assert await other.admit(2)
        assert discord.bot.dave_epoch == other.epoch


async def test_sender_of_the_last_server_is_forgotten():
    async with FakeDiscord() as discord:
        await join(discord)
        await discord.move(200)
        assert discord.state.dave_external_sender is None


# --- The player while the connection goes away -----------------------------


class HeldSource(AudioSource):
    """`is_opus` runs between the player's look at the connection and its use of the DAVE state. It can wait there."""

    def __init__(self):
        self.hold, self.held, self.go = False, threading.Event(), threading.Event()

    def read(self):
        return b'\xfcsecret speech'

    def is_opus(self):
        if self.hold:
            self.held.set()
            self.go.wait(30)
            self.hold = False
        return True


async def test_player_never_sends_plaintext_when_the_bot_is_moved():
    async with FakeDiscord() as discord:
        old, group = await join(discord)
        assert await group.admit(1)
        source = HeldSource()
        discord.bot.play(source)
        assert await until(lambda: old.audio)
        source.hold = True
        assert await until(source.held.is_set)

        discord.answers.clear()
        await discord.placed_in(200)
        assert await until(lambda: len(discord.voices) == 2)
        assert discord.bot.dave_protocol_version == 0
        source.go.set()
        assert await until(lambda: not source.hold)
        player = discord.bot._player
        discord.bot.stop()
        discord.answers.set()  # The player may be waiting for the new connection.
        await asyncio.to_thread(player.join)
        await asyncio.sleep(0)
        assert not [frame for voice in discord.voices for frame in voice.audio if b'secret' in frame]


@pytest.mark.parametrize('cached', [True, False])
async def test_player_never_sends_plaintext_when_the_bot_disconnects(cached):
    # An unknown channel is None, and leaving that fails early.
    async with FakeDiscord() as discord:
        _, group = await join(discord)
        assert await group.admit(1)
        if not cached:
            discord.guild.get_channel = lambda id: None
            await discord.bot.on_voice_state_update({'channel_id': '300', 'session_id': 's'})
        packets = []
        reset = discord.state._reset_dave_state

        def reset_then_play():
            reset()
            packets.append((discord.bot.is_connected(), discord.bot._get_voice_packet(b'\xfcsecret speech')))
            discord.bot.channel = discord.channel(300)  # Only what happens up to here matters.

        discord.state._reset_dave_state = reset_then_play
        await discord.bot.disconnect(force=True)
        assert packets == [(False, None)]


async def test_sending_while_not_connected_does_not_blame_the_group(caplog):
    async with FakeDiscord() as discord:
        await discord.join()
        await discord.bot.disconnect(force=True)
        timestamp = discord.bot.timestamp
        with caplog.at_level('DEBUG', logger='discord.voice_client'):
            discord.bot.send_audio_packet(b'\xfcopus', encode=False)
        assert 'not connected' in caplog.text
        assert 'DAVE' not in caplog.text
        assert discord.bot._dave_frames_dropped == 0
        assert discord.bot.timestamp == timestamp + 960


# --- A downgrade that the next upgrade overtakes ---------------------------


async def downgrade_overtaken(voice):
    voice.send(PREPARE_TRANSITION, {'transition_id': 3, 'protocol_version': 0})
    voice.send(PREPARE_EPOCH, {'epoch': 1, 'protocol_version': 1})
    voice.send(EXECUTE_TRANSITION, {'transition_id': 3})
    await voice.settle()


async def test_downgrade_executed_after_the_next_upgrade_was_announced():
    async with FakeDiscord() as discord:
        voice, group = await join(discord)
        await downgrade_overtaken(voice)
        assert await group.admit(4)
        assert discord.bot.dave_protocol_version == 1
        assert await group.heard() == 'heard'


async def test_bot_recovers_from_a_damaged_welcome_after_an_overtaken_downgrade():
    async with FakeDiscord() as discord:
        voice, group = await join(discord)
        await downgrade_overtaken(voice)
        packages = len(voice.key_packages())
        voice.send(WELCOME, numbered(4, group.add_bot()[:-1]))
        await voice.settle()
        assert voice.transitions(INVALID) == [4]
        assert len(voice.key_packages()) == packages + 1
        assert await group.admit(5)
        assert await group.heard() == 'heard'


# --- Accepting unencrypted audio after a downgrade -------------------------


@pytest.fixture
def grace(monkeypatch):
    """The grace periods with which passthrough was closed. Set `grace.seconds` to use another one."""
    grace = types.SimpleNamespace(seconds=None, asked=[])

    class Session:
        def __init__(self, *args):
            self.dave = original(*args)

        def __getattr__(self, name):
            return getattr(self.dave, name)

        def set_passthrough_mode(self, enabled, expiry):
            if not enabled:
                grace.asked.append(expiry)
                expiry = expiry if grace.seconds is None else grace.seconds
            self.dave.set_passthrough_mode(enabled, expiry)

    original = voice_state.davey.DaveSession
    monkeypatch.setattr(voice_state.davey, 'DaveSession', Session)
    yield grace
    # Before the fake server's own sessions are used again.
    monkeypatch.undo()


@pytest.mark.parametrize(
    'executed, transition_id',
    [(True, 0), (True, 4), (False, 0), (False, 4)],
)
async def test_encrypted_call_stops_accepting_plaintext(grace, executed, transition_id):
    grace.seconds = 0
    async with FakeDiscord() as discord:
        voice, group = await join(discord)
        voice.send(PREPARE_TRANSITION, {'transition_id': 3, 'protocol_version': 0})
        if executed:
            voice.send(EXECUTE_TRANSITION, {'transition_id': 3})
        voice.send(PREPARE_EPOCH, {'epoch': 1, 'protocol_version': 1})
        await voice.settle()
        assert await group.admit(transition_id)
        assert await group.heard() == 'heard'
        assert not discord.state.dave_session.can_passthrough(ALICE)


async def test_late_plaintext_is_accepted_for_ten_seconds(grace):
    async with FakeDiscord() as discord:
        voice, group = await join(discord)
        session = discord.state.dave_session
        voice.send(PREPARE_TRANSITION, {'transition_id': 3, 'protocol_version': 0})
        voice.send(EXECUTE_TRANSITION, {'transition_id': 3})
        voice.send(PREPARE_EPOCH, {'epoch': 1, 'protocol_version': 1})
        await voice.settle()
        assert await group.admit(4)
        assert grace.asked == [10]
        # davey before 0.2.0 forgets it in a new group.
        assert session.can_passthrough(ALICE) is NEW_DAVEY

        # The ten seconds are over. Later transitions don't start them again.
        session.dave.set_passthrough_mode(False, 0)
        proposals, commit = group.add_bob()
        voice.send(PROPOSALS, proposals)
        voice.send(COMMIT, numbered(5, commit))
        voice.send(EXECUTE_TRANSITION, {'transition_id': 5})
        await voice.settle()
        assert discord.bot.dave_epoch == group.epoch + 1
        assert not session.can_passthrough(ALICE)


# --- A commit for a group that the bot isn't in ----------------------------


async def test_commit_that_does_not_concern_the_bot():
    # It was on its way when the bot reported the damaged welcome.
    async with FakeDiscord() as discord:
        voice, group = await join(discord)
        voice.send(WELCOME, numbered(7, group.add_bot()[:-1]))
        _, commit = group.add_bob()
        voice.send(COMMIT, numbered(8, commit))
        await voice.settle()
        assert voice.transitions(TRANSITION_READY) == []
        assert voice.transitions(INVALID) == [7]
        assert len(voice.key_packages()) == 2


# --- The executed callback -------------------------------------------------


async def test_executed_callback_is_only_for_transitions_that_were_executed():
    async with FakeDiscord() as discord:
        executed = []
        discord.bot.on_dave_transition_executed = lambda *args: executed.append(args)
        voice, group = await join(discord)
        voice.send(WELCOME, numbered(7, group.add_bot()[:-1]))
        voice.send(EXECUTE_TRANSITION, {'transition_id': 7})  # For the rest of the call
        await voice.settle()
        assert executed == []
        assert await group.admit(8)
        assert executed == [(8, 1)]


# --- Moving to another channel ---------------------------------------------


@pytest.mark.parametrize('state_first', [True, False])
async def test_bot_is_heard_after_a_move(state_first):
    async with FakeDiscord() as discord:
        _, group = await join(discord)
        assert await group.admit(1)
        discord.state_first = state_first
        voice = await discord.move(200)
        assert discord.bot.channel.id == 200
        group = Group(voice, 200)
        voice.send(EXTERNAL_SENDER, group.mls.sender)
        assert await group.admit(1)
        assert await group.heard() == 'heard'


@pytest.mark.parametrize('state_first', [True, False])
async def test_joining_keeps_a_channel_that_is_not_cached(state_first):
    # fetch_guild and fetch_channel give such a channel.
    async with FakeDiscord() as discord:
        channel = discord.bot.channel
        discord.guild.get_channel = lambda id: None
        discord.state_first = state_first
        await discord.join()
        now, discord.bot.channel = discord.bot.channel, channel  # disconnect() needs one.
        assert now is channel
