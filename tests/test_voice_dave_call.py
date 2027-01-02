"""Encrypted calls from end to end: a real voice connection and real davey sessions, on the shared fake of a voice server."""

import asyncio
import json
import struct
import threading
import types

import pytest

pytest.importorskip('davey')
pytest.importorskip('nacl')

import davey
from nacl.secret import Aead

from discord.player import AudioSource
from fakes import payloads
from fakes.clock import fake_clock, until
from fakes.voice import (
    ACK,
    ALICE,
    COMMIT,
    COMMIT_WELCOME,
    CONNECT,
    DISCONNECT,
    DISCOVERY,
    EPOCH,
    EXECUTE,
    HELLO,
    INVALID,
    KEY,
    PACKAGE,
    PREPARE,
    PROPOSALS,
    READY,
    SENDER,
    SESSION_DESCRIPTION,
    SPEAKING,
    TRANSITION_READY,
    WELCOME,
    Call,
    Group,
    Mls,
    Peer,
    vec,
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


def key_packages(link):
    return [raw[1:] for raw in link.received if isinstance(raw, bytes) and raw[0] == PACKAGE]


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


# --- Proposals for a group that the bot isn't in ---------------------------


@pytest.mark.asyncio
async def test_proposals_for_the_group_it_left_keep_the_key_package():
    async with Call() as call:
        link, group = await join(call)
        link.push(group.start() + group.admit(1, corrupt=True))
        frames, _ = add_bob(call, group)
        link.push(frames)
        await settled(link)
        assert transitions(link, INVALID) == [1]
        assert len(key_packages(link)) == 2  # The first, and one after the damaged welcome.


@pytest.mark.asyncio
async def test_proposals_it_can_use_still_count_after_some_it_cannot():
    async with Call() as call:
        link, group = await join(call)
        stale = b'\0' + vec(group.mls.add(5, Peer(group.mls, BOB, 100).key_package))
        link.push([call.rules.send(SENDER, group.mls.sender), call.rules.send(PROPOSALS, stale)])
        link.push([call.rules.send(PROPOSALS, group.propose(add=group.alice.key_package))])
        await settled(link)
        assert len(call.rules.commits) == 1
        assert len(key_packages(link)) == 1


class BusyServer:
    """Adds the bot again and again until it's in, while frames take `LATENCY` seconds each way.

    A key package that comes while an older one is being committed waits until that is done. The protocol text allows that.
    """

    LATENCY = 0.02

    def __init__(self, call, group, commit_time):
        self.call, self.group, self.commit_time = call, group, commit_time
        self.read = len(call.link.received)
        self.bot_is_in = False
        self.newest, self.busy, self.welcomes = None, False, 0

    def later(self, delay, function, *args):
        asyncio.get_running_loop().call_later(delay, function, *args)

    def send(self, frames):
        self.later(self.LATENCY, self.call.link.push, frames)

    async def run(self):
        while True:
            for raw in self.call.link.received[self.read :]:
                self.read += 1
                self.later(self.LATENCY, self.receive, raw)
            await asyncio.sleep(0.001)

    def receive(self, raw):
        if isinstance(raw, bytes) and raw[0] == PACKAGE:
            self.newest = raw[1:]
            self.start()

    def start(self):
        if self.newest and not self.busy:
            package, self.newest, self.busy = self.newest, None, True
            self.later(self.commit_time, self.add_bot, package)

    def add_bot(self, package, damage=False):
        group, rules = self.group, self.call.rules
        proposals = group.propose(add=package, remove=group.bot_leaf if self.bot_is_in else None)
        result = group.alice.commit(proposals)
        group.alice.enter(commit=result.commit)
        self.bot_is_in, self.busy = True, False
        self.welcomes += 1
        welcome = numbered(self.welcomes, result.welcome[:-1] if damage else result.welcome)
        # Unlike `Group.admit`, this doesn't wait until the bot has answered the welcome before.
        self.send(rules.emit([rules.dave.script(WELCOME, welcome)]))
        self.start()

    def bob_joins(self):
        """His proposals and commit are on their way to the bot when it reports the damaged welcome."""
        frames, commit = add_bob(self.call, self.group)
        self.busy = True
        self.send(frames)
        self.later(self.commit_time, self.bob_joined, commit)

    def bob_joined(self, commit):
        self.group.alice.enter(commit=commit)
        self.call.rules.dave.epoch += 1
        self.busy = False
        self.start()


@pytest.mark.parametrize('commit_time', [0.5, 1])
@fake_clock
async def test_bot_and_server_stop_missing_each_other(commit_time):
    # One damaged welcome while Bob joins. If the bot answers his proposals with another key package, it makes the
    # welcome for the one before useless, and so on.
    async with Call(memory=True) as call:
        link, group = await join(call)
        link.push([call.rules.send(SENDER, group.mls.sender)])
        await settled(link)
        server = BusyServer(call, group, commit_time * BusyServer.LATENCY)
        server.add_bot(key_packages(link)[0], damage=True)
        server.bob_joins()
        running = asyncio.ensure_future(server.run())
        await asyncio.sleep(3)
        running.cancel()
        refused = transitions(link, INVALID)
        assert call.bot.dave_epoch == group.epoch, f'{server.welcomes} welcomes, {len(refused)} refused'
        assert server.welcomes == 2 and refused == [1]


# --- The external sender ---------------------------------------------------


@pytest.mark.asyncio
async def test_sender_that_comes_before_the_call_is_encrypted():
    async with Call(legacy=True, peer_version=0) as call:
        link = await call.join()
        group = Group(call.rules)
        link.push([call.rules.send(SENDER, group.mls.sender)])
        assert await heard(call, group) == 'plaintext'
        link.push(call.rules.emit([call.rules.dave.prepare_epoch(1)]))
        await settled(link)
        await admit(link, group, 1)
        assert transitions(link, INVALID) == []
        assert call.bot.dave_epoch == group.epoch == 1
        assert await heard(call, group) == 'heard'


@pytest.mark.asyncio
async def test_sender_that_changes_while_the_bot_is_in_a_group():
    # davey refuses it until the group is gone.
    async with Call() as call:
        link, group = await in_group(call)
        group.mls = Mls(100)
        link.push([call.rules.send(SENDER, group.mls.sender)])
        link.push(call.rules.emit([call.rules.dave.prepare_epoch(1)]))
        await settled(link)
        await admit(link, group, 2)
        assert transitions(link, INVALID) == []
        assert call.bot.dave_epoch == group.epoch == 1
        assert await heard(call, group) == 'heard'


@pytest.mark.asyncio
async def test_sender_of_the_last_server_is_forgotten():
    async with Call() as call:
        link, group = await join(call)
        link.push([call.rules.send(SENDER, group.mls.sender)])
        await settled(link)
        call.queue(call.place.join(101))
        await wait(lambda: len(call.links) == 2 and call.bot.is_connected())
        assert call.state.dave_external_sender is None


# --- The player while the connection goes away -----------------------------


class HeldSource(AudioSource):
    """`is_opus` runs between the player's look at the connection and its use of the DAVE state. It can wait there."""

    def __init__(self):
        self.reads = 0
        self.hold, self.held, self.go = False, threading.Event(), threading.Event()

    def read(self):
        self.reads += 1  # The player has dealt with the frame before.
        return b'\xfcsecret speech'

    def is_opus(self):
        if self.hold:
            self.held.set()
            self.go.wait(30)
            self.hold = False
        return True


def plaintext(call):
    """The packets that carry the speech of `HeldSource` without DAVE. The server drops some before it looks inside."""
    packets = [packet for packet in call.rules.datagrams if packet[0] >> 6 == 2]
    opened = [Aead(KEY).decrypt(packet[12:-4], packet[:12], packet[-4:] + bytes(20)) for packet in packets]
    return [frame for frame in opened if b'secret' in frame]


@pytest.mark.asyncio
async def test_player_never_sends_plaintext_when_the_bot_is_moved():
    async with Call() as call:
        await in_group(call)
        source = HeldSource()
        call.bot.play(source)
        await wait(lambda: call.rules.audio)
        source.hold = True
        await wait(source.held.is_set)

        # The bot has a socket for the new server, and doesn't know yet that this call is encrypted too.
        call.gates[SESSION_DESCRIPTION].clear()
        call.queue(call.place.join(101))
        await wait(lambda: len(call.links) == 2 and call.link.authenticated and call.rules.chosen)
        assert call.bot.dave_protocol_version == 0
        reads = source.reads
        source.go.set()
        await wait(lambda: source.reads > reads)
        await udp_arrived(call)
        assert plaintext(call) == []

        player = call.bot._player
        call.bot.stop()
        call.gates[SESSION_DESCRIPTION].set()  # The player is waiting for the new connection.
        await asyncio.get_running_loop().run_in_executor(None, player.join)
        await wait(call.bot.is_connected)
        await udp_arrived(call)
        assert plaintext(call) == []


@pytest.mark.parametrize('cached', [True, False])
@pytest.mark.asyncio
async def test_player_never_sends_plaintext_when_the_bot_disconnects(cached):
    # Also while the bot is in a channel that isn't cached.
    async with Call() as call:
        await in_group(call)
        channel = call.bot.channel
        if not cached:
            call.guild._remove_channel(call.guild.get_channel(101))
            call.hold = True
            call.place.link = None  # Discord hasn't closed the old websocket yet.
            call.queue(call.place.join(101))
            call.arrive(call.pending[0])
            await wait(lambda: call.bot.channel is not channel)
            call.hold = False
        assert call.bot.is_connected()
        packets = []
        reset = call.state._reset_dave_state

        def reset_then_play():
            reset()
            packets.append((call.bot.is_connected(), call.bot._get_voice_packet(b'\xfcsecret speech')))
            call.bot.channel = channel  # Only what happens up to here matters.

        call.state._reset_dave_state = reset_then_play
        await call.bot.disconnect(force=True)
        assert packets == [(False, None)]


@pytest.mark.asyncio
async def test_losing_the_connection_while_sending_does_not_blame_the_group(caplog, monkeypatch):
    async with Call() as call:
        await call.join()
        await call.bot.disconnect(force=True)
        sequence, timestamp = call.bot.sequence, call.bot.timestamp
        real, answers = call.bot.is_connected, [True]  # It was still connected when send_audio_packet() looked
        monkeypatch.setattr(call.bot, 'is_connected', lambda: answers.pop() if answers else real())
        with caplog.at_level('DEBUG', logger='discord.voice_client'):
            assert call.bot.send_audio_packet(b'\xfcopus', encode=False) is False
        assert 'not connected' in caplog.text
        assert 'DAVE' not in caplog.text
        assert call.bot._dave_frames_dropped == 0
        assert call.bot.sequence == sequence + 1
        assert call.bot.timestamp == timestamp + 960


# --- A downgrade that the next upgrade overtakes ---------------------------


async def downgrade_overtaken(call):
    script(
        call,
        (PREPARE, {'transition_id': 3, 'protocol_version': 0}),
        (EPOCH, {'epoch': 1, 'protocol_version': 1}),
        (EXECUTE, {'transition_id': 3}),
    )
    await settled(call.link)


@pytest.mark.asyncio
async def test_downgrade_executed_after_the_next_upgrade_was_announced():
    async with Call(legacy=True) as call:
        link, group = await join(call)
        link.push([call.rules.send(SENDER, group.mls.sender)])
        await downgrade_overtaken(call)
        await admit(link, group, 4)
        assert transitions(link, INVALID) == []
        assert call.bot.dave_protocol_version == 1
        assert await heard(call, group) == 'heard'


@pytest.mark.asyncio
async def test_bot_recovers_from_a_damaged_welcome_after_an_overtaken_downgrade():
    async with Call(legacy=True) as call:
        link, group = await join(call)
        link.push([call.rules.send(SENDER, group.mls.sender)])
        await downgrade_overtaken(call)
        packages = len(key_packages(link))
        link.push(group.admit(4, corrupt=True))
        await settled(link)
        assert transitions(link, INVALID) == [4]
        assert len(key_packages(link)) == packages + 1
        await admit(link, group, 5)
        assert await heard(call, group) == 'heard'


# --- Accepting unencrypted audio after a downgrade -------------------------


@pytest.fixture
def grace(monkeypatch):
    """The grace periods with which passthrough was closed, and those with which it was opened.

    Set `grace.seconds` to close it with another one.
    """
    grace = types.SimpleNamespace(seconds=None, asked=[], opened=[])

    class Session:
        def __init__(self, *args):
            self.dave = original(*args)

        def __getattr__(self, name):
            return getattr(self.dave, name)

        def set_passthrough_mode(self, enabled, expiry):
            if not enabled:
                grace.asked.append(expiry)
                expiry = expiry if grace.seconds is None else grace.seconds
            else:
                grace.opened.append(expiry)
            self.dave.set_passthrough_mode(enabled, expiry)

    original = davey.DaveSession
    monkeypatch.setattr(davey, 'DaveSession', Session)
    return grace


@pytest.mark.parametrize(
    'executed, transition_id',
    [(True, 0), (True, 4), (False, 0), (False, 4)],
)
@pytest.mark.asyncio
async def test_encrypted_call_stops_accepting_plaintext(grace, executed, transition_id):
    grace.seconds = 0
    async with Call(legacy=True) as call:
        link, group = await join(call)
        link.push([call.rules.send(SENDER, group.mls.sender)])
        script(call, (PREPARE, {'transition_id': 3, 'protocol_version': 0}))
        if executed:
            script(call, (EXECUTE, {'transition_id': 3}))
        script(call, (EPOCH, {'epoch': 1, 'protocol_version': 1}))
        await settled(link)
        await admit(link, group, transition_id)
        assert await heard(call, group) == 'heard'
        assert not call.state.dave_session.can_passthrough(ALICE)


@pytest.mark.parametrize('transition_id', [0, 4])
@pytest.mark.asyncio
async def test_bot_that_encrypts_the_call_stops_accepting_plaintext(grace, transition_id):
    grace.seconds = 0
    async with Call(legacy=True) as call:
        link, group = await join(call)
        link.push([call.rules.send(SENDER, group.mls.sender)])
        script(
            call,
            (PREPARE, {'transition_id': 3, 'protocol_version': 0}),
            (EPOCH, {'epoch': 1, 'protocol_version': 1}),
        )
        await settled(link)
        group.transition_id = transition_id
        link.push([call.rules.send(PROPOSALS, group.propose(add=group.alice.key_package))])
        assert await heard(call, group) == 'heard'
        assert len(call.rules.commits) == 1
        assert not call.state.dave_session.can_passthrough(ALICE)


@pytest.mark.asyncio
async def test_late_plaintext_is_accepted_for_ten_seconds(grace):
    async with Call(legacy=True) as call:
        link, group = await join(call)
        session = call.state.dave_session
        link.push([call.rules.send(SENDER, group.mls.sender)])
        script(
            call,
            (PREPARE, {'transition_id': 3, 'protocol_version': 0}),
            (EXECUTE, {'transition_id': 3}),
            (EPOCH, {'epoch': 1, 'protocol_version': 1}),
        )
        await settled(link)
        await admit(link, group, 4)
        assert grace.asked == [10]
        # davey before 0.2.0 forgets it in a new group.
        assert session.can_passthrough(ALICE) is NEW_DAVEY

        # The ten seconds are over. Later transitions don't start them again.
        session.dave.set_passthrough_mode(False, 0)
        send_bob(call, group, 5)
        await settled(link)
        assert call.bot.dave_epoch == group.epoch == 2
        assert transitions(link, TRANSITION_READY)[-1] == 5 and call.rules.dave.pending is None
        assert not session.can_passthrough(ALICE)


# --- A commit for a group that the bot isn't in ----------------------------


@pytest.mark.asyncio
async def test_commit_that_does_not_concern_the_bot():
    # It was on its way when the bot reported the damaged welcome.
    async with Call() as call:
        link, group = await join(call)
        link.push([call.rules.send(SENDER, group.mls.sender), *group.admit(7, corrupt=True)])
        send_bob(call, group, 8)
        await settled(link)
        assert transitions(link, TRANSITION_READY) == []
        assert transitions(link, INVALID) == [7]
        assert len(key_packages(link)) == 2


@pytest.mark.asyncio
async def test_commit_that_comes_before_the_external_sender():
    async with Call() as call:
        link, group = await join(call)
        send_bob(call, group, 8)
        await settled(link)
        assert transitions(link, TRANSITION_READY) == []
        assert transitions(link, INVALID) == []
        assert len(key_packages(link)) == 1


# --- The executed callback -------------------------------------------------


@pytest.mark.asyncio
async def test_executed_callback_is_only_for_transitions_that_were_executed():
    async with Call() as call:
        executed = []
        call.bot.on_dave_transition_executed = lambda *args: executed.append(args)
        link, group = await join(call)
        link.push(group.start() + group.admit(7, corrupt=True))
        script(call, (EXECUTE, {'transition_id': 7}))  # For the rest of the call
        await settled(link)
        assert transitions(link, INVALID) == [7]
        assert executed == []
        await admit(link, group, 8)
        assert executed == [(8, 1)]


# --- Moving to another channel ---------------------------------------------


@pytest.mark.parametrize('state_first', [True, False])
@pytest.mark.asyncio
async def test_bot_is_heard_after_a_move(state_first):
    async with Call() as call:
        await in_group(call)
        call.place.state_first = state_first
        call.hold = True
        call.gates['open'].clear()
        call.queue(call.place.join(101))
        first, second = call.pending
        call.arrive(first)
        # The bot has dealt with it, and the other one still comes before it logs in at the new server.
        await wait(lambda: call.bot.channel.id == 101 if state_first else not call.bot.is_connected())
        call.arrive(second)
        call.gates['open'].set()
        await wait(lambda: len(call.links) == 2 and call.link.authenticated and call.rules.package)
        assert call.bot.channel.id == 101
        group = Group(call.rules)
        call.link.push(group.start() + group.admit(1))
        assert await heard(call, group) == 'heard'
        assert transitions(call.link, INVALID) == []


@pytest.mark.parametrize('state_first', [True, False])
@pytest.mark.asyncio
async def test_joining_keeps_a_channel_that_is_not_cached(state_first):
    # fetch_guild and fetch_channel give such a channel.
    async with Call() as call:
        channel = call.bot.channel
        call.guild._remove_channel(channel)
        call.place.state_first = state_first
        await call.join()
        now, call.bot.channel = call.bot.channel, channel  # disconnect() needs one.
        assert now is channel


# --- The hooks of an extension ---------------------------------------------


@pytest.mark.asyncio
async def test_hooks_see_every_frame():
    # Also those from before there is a group. Otherwise an extension can't see how the encryption starts.
    async with Call(legacy=True, peer_version=0) as call:
        texts, binaries = [], []

        async def hook(ws, message):
            if message['op'] != ACK:  # Answers to heartbeats depend on the time.
                texts.append(message['op'])

        async def binary_hook(ws, op, seq, payload):
            binaries.append((ws, op, seq, payload))

        call.state.hook, call.state.binary_hook = hook, binary_hook
        link = await call.join()
        assert texts == [HELLO, READY, SESSION_DESCRIPTION]
        assert call.state.dave_session is None
        frame = call.rules.send(SENDER, Group(call.rules).mls.sender)
        link.push([frame])
        await settled(link)
        assert binaries == [(call.state.ws, SENDER, frame.seq, frame.data)]
        assert call.state.ws.seq_ack == frame.seq


@pytest.mark.asyncio
async def test_binary_hook_runs_after_the_frame_took_effect():
    async with Call() as call:
        epochs = {}

        async def hook(ws, op, seq, payload):
            epochs[op] = call.bot.dave_epoch

        call.state.binary_hook = hook
        await in_group(call)
        assert epochs[WELCOME] == 1


# --- Upgrades, downgrades and their callbacks ------------------------------


def callbacks(call):
    """What the bot tells the program about the encryption."""
    events = []
    for name in ('transition_prepared', 'transition_executed', 'epoch_prepared'):
        setattr(call.bot, f'on_dave_{name}', lambda *args, name=name: events.append((name, *args)))
    return events


def prepare(call, transition_id, version):
    call.link.push(call.rules.emit([call.rules.dave.prepare(transition_id, version)]))


@pytest.mark.asyncio
async def test_new_epoch_encrypts_a_call_that_was_not():
    async with Call(legacy=True, peer_version=0) as call:
        events = callbacks(call)
        link = await call.join()
        assert call.state.dave_session is None
        link.push(call.rules.emit([call.rules.dave.prepare_epoch(1)]))
        await settled(link)
        assert call.bot.dave_protocol_version == 1
        assert len(key_packages(link)) == 1
        assert events == [('epoch_prepared', 1, 1)]


@pytest.mark.asyncio
async def test_transition_encrypts_a_call_that_was_not():
    async with Call(legacy=True, peer_version=0) as call:
        events = callbacks(call)
        link = await call.join()
        assert call.state.dave_session is None
        call.rules.dave.others_ready = False
        prepare(call, 7, 1)
        await settled(link)
        assert len(key_packages(link)) == 1
        assert transitions(link, TRANSITION_READY) == [7]
        assert events == [('transition_prepared', 7, 1)]
        await execute(call)
        assert events[1:] == [('transition_executed', 7, 1)]


@pytest.mark.asyncio
async def test_downgrade_waits_for_the_others(grace):
    async with Call(legacy=True) as call:
        events = callbacks(call)
        link, group = await in_group(call)
        events.clear()
        generation = call.state.dave_session_generation
        call.rules.dave.others_ready = False
        prepare(call, 3, 0)
        await settled(link)
        assert grace.opened == [120]
        assert transitions(link, TRANSITION_READY) == [1, 3]
        assert events == [('transition_prepared', 3, 0)]
        assert call.bot.dave_protocol_version == 1
        assert call.state.dave_session_generation == generation
        await execute(call)
        assert events[1:] == [('transition_executed', 3, 0)]
        assert call.bot.dave_protocol_version == 0 and call.state.dave_downgraded
        # davey drops the group, so a receive extension must not retry with it.
        assert call.state.dave_session_generation == generation + NEW_DAVEY


@pytest.mark.parametrize('version', [0, 1])
@pytest.mark.asyncio
async def test_transition_zero_is_executed_at_once(version):
    async with Call(legacy=True) as call:
        events = callbacks(call)
        link, group = await in_group(call)
        events.clear()
        generation = call.state.dave_session_generation
        prepare(call, 0, version)
        await settled(link)
        assert transitions(link, TRANSITION_READY) == [1]
        assert call.state.dave_pending_transitions == {}
        assert call.bot.dave_protocol_version == version
        assert events == [('transition_prepared', 0, version), ('transition_executed', 0, version)]
        assert call.state.dave_session_generation == generation + (NEW_DAVEY and not version)


@pytest.mark.parametrize('name', ['transition_prepared', 'transition_executed', 'epoch_prepared'])
@pytest.mark.parametrize('transition_id', [0, 7])
@pytest.mark.asyncio
async def test_callback_that_fails_does_not_disturb_the_call(caplog, name, transition_id):
    async with Call(legacy=True) as call:
        link, group = await in_group(call)
        events = callbacks(call)

        def fail(*args):
            raise RuntimeError('the callback failed')

        setattr(call.bot, f'on_dave_{name}', fail)
        prepare(call, transition_id, 0)
        assert await heard(call, group) == 'plaintext'
        link.push(call.rules.emit([call.rules.dave.prepare_epoch(1)]))
        await settled(link)
        assert 'the callback failed' in caplog.text
        expected = [('transition_prepared', transition_id, 0), ('transition_executed', transition_id, 0)]
        assert events == [event for event in [*expected, ('epoch_prepared', 1, 1)] if event[0] != name]
        assert transitions(link, TRANSITION_READY) == ([1, 7] if transition_id else [1])
        assert transitions(link, INVALID) == []
        assert len(key_packages(link)) == 2
        await admit(link, group, 8)
        assert await heard(call, group) == 'heard'


@pytest.mark.parametrize('transition_id', [0, 7])
@pytest.mark.parametrize('own', [False, True], ids=['welcome', 'commit'])
@pytest.mark.asyncio
async def test_new_group_waits_for_its_transition(own, transition_id):
    async with Call() as call:
        events = callbacks(call)
        link, group = await join(call)
        call.rules.dave.others_ready = False
        group.transition_id = transition_id
        link.push(group.start())
        if not own:
            link.push(group.admit(transition_id))
        await settled(link)
        assert transitions(link, TRANSITION_READY) == ([7] if transition_id else [])
        assert call.state.dave_pending_transitions == ({7: 1} if transition_id else {})
        if NEW_DAVEY:
            assert await heard(call, group) == ('silence' if transition_id else 'heard')
        await execute(call)
        assert await heard(call, group) == 'heard'
        assert events == ([('transition_executed', 7, 1)] if transition_id else [])


# --- Who is in the call ----------------------------------------------------


def in_channel(call, user_id, channel_id=100):
    """The gateway says that this user is in a voice channel."""
    state = payloads.voice_state(str(user_id), guild_id=call.place.guild, channel_id=str(channel_id), session_id='other')
    call.client._connection.parse_voice_state_update(state)


@pytest.mark.asyncio
async def test_members_are_known_from_the_voice_server():
    async with Call() as call:
        link = await call.join()
        link.push([call.rules.send(CONNECT, {'user_ids': ['10', '11']})])
        await settled(link)
        assert call.state.dave_known_user_ids == {10, 11}
        link.push([call.rules.send(CONNECT, {'user_ids': ['13']})])
        link.push([call.rules.send(SPEAKING, {'user_id': '12', 'ssrc': 5, 'speaking': 1})])
        await settled(link)
        assert call.state.dave_known_user_ids == {10, 11, 12, 13}
        link.push([call.rules.send(DISCONNECT, {'user_id': '11'})])
        await settled(link)
        assert call.state.dave_known_user_ids == {10, 12, 13}


@pytest.mark.parametrize('others', [[12], [], None], ids=['somebody', 'nobody', 'unknown'])
@pytest.mark.asyncio
async def test_members_are_known_from_the_channel(others):
    async with Call() as call:
        in_channel(call, 10)
        in_channel(call, 11)
        await call.join()
        assert 42 in call.bot.channel.voice_states  # The bot itself, which doesn't count.
        assert call.state.dave_known_user_ids == {10, 11}

        for user_id in others or []:
            in_channel(call, user_id, 101)
        if others is None:
            # The channel can be any object that a program made.
            call.guild._remove_channel(call.guild.get_channel(101))
            call.bot.channel = types.SimpleNamespace(id=100, guild=call.guild)
        call.gates[READY].clear()
        call.queue(call.place.join(101))
        await wait(lambda: len(call.links) == 2 and call.link.authenticated)
        call.state.dave_known_user_ids.add(99)  # From the server before
        call.gates[READY].set()
        await wait(call.bot.is_connected)
        assert call.state.dave_known_user_ids == set(others or [])


def commits(link):
    return sum(isinstance(raw, bytes) and raw[0] == COMMIT_WELCOME for raw in link.received)


@pytest.mark.parametrize('known', [True, False])
@pytest.mark.asyncio
async def test_only_members_of_the_call_get_into_the_group(known):
    async with Call() as call:
        link, group = await in_group(call)
        before = commits(link)
        (connect, proposals), _ = add_bob(call, group)
        link.push([connect, proposals] if known else [proposals])
        await settled(link)
        assert commits(link) == before + known
        assert len(key_packages(link)) == (1 if known else 2)
        if not known:
            # The bot wants to join again. The fake doesn't take that from a member of the group.
            call.expected.append('4020 unexpected or reused key package')


@pytest.mark.asyncio
async def test_group_starts_without_knowing_the_members():
    # The gateway and the voice server haven't said who is there.
    async with Call() as call:
        link, group = await join(call)
        link.push([call.rules.send(SENDER, group.mls.sender)])
        link.push([call.rules.send(PROPOSALS, group.propose(add=group.alice.key_package))])
        assert await heard(call, group) == 'heard'
        assert len(call.rules.commits) == 1


@pytest.mark.asyncio
async def test_revoked_proposal_is_not_committed():
    async with Call() as call:
        link, group = await in_group(call)
        link.push([call.rules.send(CONNECT, {'user_ids': [str(BOB), '12']})])
        link.push([call.rules.send(PROPOSALS, group.propose(add=Peer(group.mls, BOB, 100).key_package))])
        link.push([group.revoke(next(iter(group.proposals)))])
        await settled(link)
        assert call.rules.commits == []  # Its commit came too late.
        link.push([call.rules.send(PROPOSALS, group.propose(add=Peer(group.mls, 12, 100).key_package))])
        await settled(link)
        # The server takes only a commit of exactly the proposals that are left.
        assert len(call.rules.commits) == 1
        assert call.bot.dave_epoch == group.epoch == 2


@pytest.mark.asyncio
async def test_commit_without_a_new_member_has_no_welcome():
    async with Call() as call:
        link, group = await in_group(call)
        link.push([call.rules.send(PROPOSALS, group.propose(remove=0))])
        await settled(link)
        assert len(call.rules.commits) == 1
        assert call.bot.dave_epoch == group.epoch == 2
