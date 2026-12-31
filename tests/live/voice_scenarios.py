"""Calls between the two bots: playing, moving, leaving, faults and encryption."""

from __future__ import annotations

import array
import asyncio
import contextlib
import math
import struct
import time
from typing import Any, AsyncIterator, Callable, List, NamedTuple, Optional, Tuple

import discord
from proxy import GATEWAY, VOICE, Link, Message
from runner import Failed, Run, Times, scenario

davey: Any
nacl: Any
try:
    import davey
    import nacl.secret
except ImportError:  # The program says so and leaves these scenarios out
    davey = nacl = None


class Tone(discord.AudioSource):
    """A sine wave that never ends."""

    def __init__(self, frequency: int = 440) -> None:
        # One second, so the wave fits without a jump
        wave = (int(3000 * math.sin(2 * math.pi * frequency * n / 48000)) for n in range(48000))
        self._sound = array.array('h', (sample for value in wave for sample in (value, value))).tobytes()
        self._at = 0

    def read(self) -> bytes:
        frame = self._sound[self._at : self._at + 3840]
        self._at = (self._at + 3840) % len(self._sound)
        return frame


class Packet(NamedTuple):
    at: float
    ssrc: int
    sequence: int
    clear: bool  # we could decrypt it


class Ear:
    """Notes the voice packets that a bot receives."""

    def __init__(self, run: Run, voice: Any) -> None:
        self._run = run
        self._voice = voice
        self.packets: List[Packet] = []
        voice._connection.add_socket_listener(self._received)

    def stop(self) -> None:
        self._voice._connection.remove_socket_listener(self._received)

    def _received(self, data: bytes) -> None:
        # Version 2 and payload type 120, which is Opus. Others are control messages
        if len(data) > 12 and data[0] >> 6 == 2 and data[1] & 0x7F == 120:
            sequence, _, ssrc = struct.unpack_from('>HII', data, 2)
            self.packets.append(Packet(time.perf_counter(), ssrc, sequence, self._can_read(data)))

    def _can_read(self, data: bytes) -> bool:
        connection = self._voice._connection
        header = 12 + 4 * (data[0] & 0x0F)
        extended = data[0] & 0x10
        header += 4 if extended else 0
        try:
            key = nacl.secret.Aead(bytes(connection.secret_key))
            audio = key.decrypt(data[header:-4], data[:header], data[-4:] + bytes(20))
            if extended:
                audio = audio[4 * struct.unpack_from('>H', data, header - 2)[0] :]
            with connection.dave_lock:
                if connection.dave_protocol_version:
                    other = next(id for id in self._run.bot_names if int(id) != connection.user.id)
                    connection.dave_session.decrypt(int(other), davey.MediaType.audio, audio)
        except Exception:
            return False
        return True

    def since(self, at: float, ssrc: int) -> List[Packet]:
        return [packet for packet in list(self.packets) if packet.at >= at and packet.ssrc == ssrc]

    async def hears(self, speaker: Any, what: str) -> None:
        """Half a second of audio from the other bot arrives, in order."""
        started = time.perf_counter()
        # The speaker can get a new SSRC while it reconnects, so ask for it each time
        await self._run.until(lambda: len(self.since(started, speaker.ssrc)) >= 25, f'25 voice packets {what}')
        packets = self.since(started, speaker.ssrc)
        steps = [(b.sequence - a.sequence) % 65536 for a, b in zip(packets, packets[1:])]
        late = sum(step == 0 or step > 32768 for step in steps)
        lost = sum(step - 1 for step in steps if 0 < step <= 32768)
        clear = sum(packet.clear for packet in packets)
        self._run.trace.write('heard', when=what, packets=len(packets), lost=lost, out_of_order=late, decrypted=clear)
        # The network may lose or swap some of them
        self._run.expect(late <= 2, f'the packets {what} are in order')

    async def is_quiet(self, what: str) -> None:
        await asyncio.sleep(0.5)  # for the packets on their way, and the silence that ends the audio
        started = time.perf_counter()
        await asyncio.sleep(1.5)
        count = len([packet for packet in list(self.packets) if packet.at >= started])
        self._run.expect(not count, f'no voice packets {what} ({count} came)')


def voice_events(run: Run, name: str, since: int) -> Tuple[List[Message], List[Message]]:
    """The state events of a bot, and its server events."""
    id = str(run.accounts[name].id)
    return (
        run.messages('VOICE_STATE_UPDATE', since=since, bot=name, user=id),
        run.messages('VOICE_SERVER_UPDATE', since=since, bot=name),
    )


async def order(run: Run, name: str, since: int, what: str) -> None:
    """Note which event of a join or a move came first."""
    await run.until(lambda: all(voice_events(run, name, since)), f'both events of {what}')
    state, server = (events[0] for events in voice_events(run, name, since))
    first, second = ('state', 'server') if state.at < server.at else ('server', 'state')
    run.note(f'{what}: the {first} event came first, the {second} event {abs(state.at - server.at) * 1000:.0f} ms later.')


async def join(run: Run, client: Any, channel: str, what: str = '') -> Any:
    name, mark = client.account.name, run.mark()
    what = what or f'{name} joins {channel}'
    voice = await run.soon(client.channel(channel).connect(timeout=Times.patience, reconnect=True), what)
    await order(run, name, mark, what)
    return voice


async def leave(run: Run, client: Any) -> None:
    await run.soon(client.server.voice_client.disconnect(), 'disconnect()')
    run.expect(client.server.voice_client is None, f'{client.account.name} has no voice client after disconnect()')


def voice_of(name: str) -> Callable[[Link], bool]:
    return lambda link: link.bot == name and link.kind == VOICE


def voice_link(run: Run, name: str) -> Link:
    link = run.proxy.link(name, VOICE)
    if link is None:
        raise Failed(f'{name} has no voice connection')
    return link


@contextlib.asynccontextmanager
async def call(run: Run) -> AsyncIterator[Tuple[Any, Any, Any, Ear]]:
    """Both bots in voice-1. The first one plays a tone, and the second one listens."""
    async with run.bot('bot-a') as a, run.bot('bot-b') as b:
        listener = await join(run, b, 'voice-1')
        speaker = await join(run, a, 'voice-1')
        ear = Ear(run, listener)
        speaker.play(Tone())
        await ear.hears(speaker, 'at first')
        yield a, b, speaker, ear


@scenario(
    'voice.play',
    'One bot plays a tone and the other one gets the packets. pause(), resume(), a new source and stop() work.',
    logins=(1, 1),
    seconds=35,
)
async def play(run: Run) -> None:
    ended: List[Optional[Exception]] = []
    async with call(run) as (a, _, speaker, ear):
        speaker.pause()
        run.expect(speaker.is_paused(), 'is_paused() after pause()')
        await ear.is_quiet('after pause()')
        speaker.resume()
        await ear.hears(speaker, 'after resume()')
        speaker.source = Tone(880)
        await ear.hears(speaker, 'from a new source')
        speaker.stop()
        await ear.is_quiet('after stop()')
        run.expect(not speaker.is_playing(), 'is_playing() is false after stop()')
        speaker.play(discord.PCMVolumeTransformer(Tone(), 0.5), after=ended.append)
        await ear.hears(speaker, 'after playing again')
        await leave(run, a)
        await run.until(lambda: ended, 'the callback of play()')
        run.expect(ended == [None], f'the audio ended without an error ({run.describe(ended[0])})')


@scenario(
    'voice.moves',
    'The audio goes on after move_to(), after being moved by the other bot, and after two moves in a row. After being '
    'disconnected by the other bot, the voice client is gone, and joining works.',
    logins=(1, 1),
    seconds=60,
)
async def moves(run: Run) -> None:
    async with call(run) as (a, b, speaker, ear):
        counts: List[Tuple[int, int]] = []

        def arrived(channel: str) -> Callable[[], bool]:
            return lambda: speaker.is_connected() and speaker.channel.id == run.place[channel]

        async def follow(mark: int, channel: str, what: str, times: int = 1) -> None:
            states = lambda: voice_events(run, 'bot-a', mark)[0]
            await run.until(lambda: len(states()) >= times, f'the events of {what}')
            await run.until(arrived(channel), f'the voice client to arrive after {what}')
            await run.soon(b.server.voice_client.move_to(b.channel(channel)), 'move_to() of the other bot')
            await ear.hears(speaker, f'after {what}')
            counts.append(tuple(len(events) for events in voice_events(run, 'bot-a', mark)))  # type: ignore

        mark = run.mark()
        await run.soon(speaker.move_to(a.channel('voice-2')), 'move_to()')
        await order(run, 'bot-a', mark, 'bot-a moves itself')
        await follow(mark, 'voice-2', 'move_to()')

        member = b.server.get_member(a.user.id)
        mark = run.mark()
        await member.move_to(b.channel('voice-1'))
        await order(run, 'bot-a', mark, 'bot-b moves bot-a')
        await follow(mark, 'voice-1', 'being moved')
        run.assume(
            'voice-move-both',
            counts == [(1, 1), (1, 1)],
            f'(state events, server events) of two moves: {counts[0]}, {counts[1]}.',
        )
        # The other bot was still in the old channel both times. The library can also be the first to close
        ends = [message for message in _ends(run) if message.info['by'] == 'discord']
        run.assume(
            'voice-old-socket',
            all(message.info.get('code') == 4014 for message in ends),
            f'With somebody left in the old channel, it was closed by {", ".join(map(_closed, ends))}.',
        )

        mark = run.mark()
        await member.move_to(b.channel('voice-2'))
        await member.move_to(b.channel('voice-1'))
        await follow(mark, 'voice-1', 'two moves in a row', times=2)
        run.note(f'Two moves in a row brought {counts[2][0]} state events and {counts[2][1]} server events.')

        mark = run.mark()
        await member.move_to(None)
        await run.until(lambda: a.server.voice_client is None, 'the voice client to go after a disconnect by the other bot')
        await run.until(lambda: not speaker.is_playing(), 'the audio to stop')
        speaker = await join(run, a, 'voice-1', 'bot-a joins after being disconnected')
        speaker.play(Tone())
        await ear.hears(speaker, 'after joining again')

        run.note(f'Old voice websockets were closed by: {", ".join(map(_closed, _ends(run)))}.')


def _ends(run: Run) -> List[Message]:
    return [m for m in run.messages('close', bot='bot-a') if m.kind == VOICE and m.info['by'] != 'program']


def _closed(end: Message) -> str:
    code = end.info.get('code')
    return f'{end.info["by"]} ({"no code" if code is None else code})'


@scenario(
    'voice.events',
    'Which events Discord sends for a join, a second join to the same channel, a leave, a second leave, and for a join, '
    'a move and a leave in a row.',
    logins=(1, 0),
    seconds=30,
)
async def events(run: Run) -> None:
    async with run.bot('bot-a') as bot:
        # Without a voice client, so nothing answers the events
        async def go(*channels: Optional[str]) -> Tuple[List[Message], List[Message]]:
            mark = run.mark()
            for channel in channels:
                await bot.server.change_voice_state(channel=channel and bot.channel(channel))
            await asyncio.sleep(Times.quiet)
            return voice_events(run, 'bot-a', mark)

        mark = run.mark()
        await bot.server.change_voice_state(channel=bot.channel('voice-1'))
        await order(run, 'bot-a', mark, 'bot-a joins without a voice client')
        await asyncio.sleep(Times.quiet)

        states, servers = await go('voice-1')
        run.assume(
            'voice-same-channel',
            (len(states), len(servers)) == (1, 0),
            f'Joining the same channel brought {len(states)} state events and {len(servers)} server events.',
        )
        states, servers = await go(None)
        run.expect([event.info['channel'] for event in states] == [None], 'a leave brings one state event')
        run.note(f'A leave brought {len(servers)} server events.')
        states, servers = await go(None)
        run.assume(
            'voice-leave-twice',
            not states and not servers,
            f'Leaving again brought {len(states)} state events and {len(servers)} server events.',
        )
        states, servers = await go('voice-1', 'voice-2', None)
        places = [event.info['channel'] for event in states]
        names = [run.place.watched[place] if place else 'none' for place in places]
        after = [event for event in servers if states and event.at > states[-1].at]
        run.assume(
            'voice-events-in-order',
            names == ['voice-1', 'voice-2', 'none'] and not after,
            f'After voice-1, voice-2 and a leave, the state events name {", ".join(names)}, '
            f'and {len(after)} of {len(servers)} server events came after the last one.',
        )


@scenario(
    'voice.reordered',
    'Joining and being moved work whichever of the two events comes first.',
    logins=(1, 1),
    seconds=45,
)
async def reordered(run: Run) -> None:
    async with run.bot('bot-a') as a, run.bot('bot-b') as b:
        listener = await join(run, b, 'voice-2')
        ear = Ear(run, listener)
        member = b.server.get_member(a.user.id)

        def is_state(message: Message) -> bool:
            return message.what == 'VOICE_STATE_UPDATE' and message.bot == 'bot-a' and message.info['user'] == str(a.user.id)

        def is_server(message: Message) -> bool:
            return message.what == 'VOICE_SERVER_UPDATE' and message.bot == 'bot-a'

        for first, second, name in ((is_state, is_server, 'state'), (is_server, is_state, 'server')):
            with run.proxy.hold(second, until=first):
                speaker = await join(run, a, 'voice-1', f'bot-a joins, made to get the {name} event first')
            speaker.play(Tone())
            with run.proxy.hold(second, until=first) as hold:
                await member.move_to(b.channel('voice-2'))
                await run.soon(hold.done.wait(), 'both events of the move')
            await run.until(lambda: speaker.channel.id == run.place['voice-2'], 'the move')
            await ear.hears(speaker, f'after a move with the {name} event first')
            await leave(run, a)


@scenario(
    'voice.faults',
    'The audio comes back after the voice websocket is cut or closed with 4015 and after lost UDP packets, and goes on '
    'while the gateway is away.',
    logins=(1, 1),
    seconds=60,
)
async def faults(run: Run) -> None:
    async with call(run) as (a, b, speaker, ear):
        voice_link(run, 'bot-a').cut()
        await ear.hears(speaker, 'after the voice websocket was cut')
        await run.until(lambda: run.proxy.link('bot-a', VOICE), 'the new voice websocket')
        await voice_link(run, 'bot-a').close(4015)
        await ear.hears(speaker, 'after close code 4015')

        link = voice_link(run, 'bot-a')
        link.stall_udp()
        await ear.is_quiet('while UDP packets get lost')
        link.flow_udp()
        await ear.hears(speaker, 'after UDP packets were lost')
        run.expect(link.open, 'the voice websocket stays open while UDP packets get lost')

        mark = run.mark()
        with run.proxy.refuse('wait', lambda link: link.bot == 'bot-a' and link.kind == GATEWAY):
            gateway = run.proxy.link('bot-a')
            assert gateway is not None
            gateway.cut()
            await run.message('open', 'a new gateway connection', since=mark, bot='bot-a')
            await ear.hears(speaker, 'while the gateway is away')
        await run.message(('READY', 'RESUMED'), 'the bot to log in again', since=mark, bot='bot-a')
        await ear.hears(speaker, 'after the gateway came back')
        run.expect(link.open, 'the voice connection does not notice that the gateway was away')
        await leave(run, a)
        await run.until(lambda: b.server.get_member(a.user.id).voice is None, 'the other bot to see that it left')


@scenario(
    'voice.new-session',
    'A call survives a new gateway session: the audio goes on, and afterwards the bot can still be moved and leave.',
    logins=(2, 1),
    seconds=40,
)
async def new_session(run: Run) -> None:
    async with call(run) as (a, b, speaker, ear):
        mark = run.mark()
        gateway = run.proxy.link('bot-a')
        assert gateway is not None
        await gateway.say({'op': 9, 'd': False})
        await run.message('GUILD_CREATE', 'the new session', since=mark, bot='bot-a')
        await ear.hears(speaker, 'after the new session began')
        if not run.expect(a.server.voice_client is speaker, 'the bot still has its voice client in the new session'):
            # It gets no events anymore, so nothing else would work, and closing the bot would leave it behind
            return await speaker.disconnect(force=True)
        await b.server.get_member(a.user.id).move_to(b.channel('voice-2'))
        await run.until(lambda: speaker.channel.id == run.place['voice-2'], 'the voice client to follow a move')
        await run.soon(b.server.voice_client.move_to(b.channel('voice-2')), 'move_to() of the other bot')
        await ear.hears(speaker, 'after the move')
        await leave(run, a)


@scenario(
    'voice.disconnect-during-connect',
    'disconnect() ends a connect() that waits for a silent voice server, and joining works afterwards.',
    logins=(1, 0),
    seconds=50,
)
async def disconnect_during_connect(run: Run) -> None:
    async with run.bot('bot-a') as bot:
        with run.proxy.refuse('silent', voice_of('bot-a')) as refusal:
            # The library can wait this long for an answer to its leave, so it has to be less than we wait
            timeout = Times.patience / 2
            connecting = asyncio.ensure_future(bot.channel('voice-1').connect(timeout=timeout, reconnect=True))
            await run.until(lambda: refusal.count or connecting.done(), 'the bot to connect to the voice server')
            started = time.perf_counter()
            await run.soon(bot.server.voice_client.disconnect(force=True), 'disconnect()')
            done, _ = await asyncio.wait([connecting], timeout=Times.patience)
            if run.expect(done, 'connect() ends after disconnect()'):
                error = None if connecting.cancelled() else connecting.exception()
                ended = 'was cancelled' if connecting.cancelled() else f'raised {run.describe(error)}'
                run.note(f'connect() {ended} {time.perf_counter() - started:.1f} s after disconnect() was called.')
        run.expect(bot.server.voice_client is None, 'no voice client is left')
        await run.until(lambda: bot.server.me.voice is None, 'Discord to say that the bot left')
        await join(run, bot, 'voice-1', 'bot-a joins after the interrupted connect()')
        await leave(run, bot)


@scenario(
    'dave.rejoin',
    'In an encrypted call the audio goes on when the other bot leaves and joins again, and after a bot asks for new keys.',
    logins=(1, 1),
    seconds=45,
)
async def rejoin(run: Run) -> None:
    async with call(run) as (_, b, speaker, ear):
        connection = speaker._connection
        if not connection.dave_protocol_version:
            raise Failed('Discord did not encrypt the call with DAVE')

        def epoch() -> Any:
            with connection.dave_lock:
                return connection.dave_session and connection.dave_session.epoch

        async def is_clear(what: str) -> None:
            """The other bot can also decrypt what it gets."""
            started = time.perf_counter()
            clear = lambda: [packet for packet in ear.since(started, speaker.ssrc) if packet.clear]
            await run.until(lambda: len(clear()) >= 25, f'25 voice packets that can be decrypted {what}')

        await is_clear('at first')
        epochs = [epoch()]
        await leave(run, b)
        await run.until(lambda: epoch() != epochs[-1], 'a new epoch after the other bot left')
        epochs.append(epoch())
        run.expect(speaker.is_playing(), 'the audio goes on while the bot is alone')
        listener = await join(run, b, 'voice-1', 'bot-b joins again')
        ear = Ear(run, listener)
        await ear.hears(speaker, 'after the other bot joined again')
        await is_clear('after the other bot joined again')
        epochs.append(epoch())
        run.expect(epochs[-1] != epochs[-2], 'a new epoch begins when the other bot joins')

        mark = run.mark()
        await connection._recover_from_invalid_commit(0)  # says that its keys are useless, and sends a new key package
        added = ('welcome', 'announce commit')
        with contextlib.suppress(Failed):
            await run.message('welcome', 'the bot to be added again', since=mark, bot='bot-a', limit=Times.patience / 2)
        got = [message.what for message in run.messages(added, since=mark, bot='bot-a')]
        run.assume('dave-readd', 'welcome' in got, f'After a new key package the bot got: {", ".join(got) or "nothing"}.')
        await ear.hears(speaker, 'after asking for new keys')
        await is_clear('after asking for new keys')
        epochs.append(epoch())
        run.note(f'Epochs of the speaking bot: {", ".join(str(number) for number in epochs)}.')
        _check_protocol(run)


def _check_protocol(run: Run) -> None:
    """Compare the opcodes of the whole scenario with the protocol text."""
    links = {message.link for message in run.messages('READY') if message.kind == VOICE}
    unknown = 0
    senders: List[int] = []
    early = proposals = 0
    transitions = set()
    for link in links:
        messages = [message for message in run.proxy.log if message.link is link]
        first = {message.what: message.at for message in reversed(messages)}
        senders.append(len({message.info['checksum'] for message in messages if message.what == 'external sender'}))
        early += first.get('external sender', math.inf) < first.get('session description', math.inf)
        joined = min(first.get('welcome', math.inf), first.get('announce commit', math.inf))
        proposals += first.get('proposals', math.inf) < joined < math.inf and 'commit and welcome' not in first
        ready = {message.info['transition_id'] for message in messages if message.what == 'transition ready'}
        executed = {message.info['transition_id'] for message in messages if message.what == 'execute transition'}
        transitions |= {m.info['transition_id'] for m in messages if m.what in ('welcome', 'announce commit')}
        unknown += len(executed - ready)
    run.assume('dave-text', not unknown, f'{unknown} transitions were executed that the bot had not said to be ready for.')
    run.assume(
        'dave-sender',
        set(senders) <= {1},
        f'The {len(links)} voice connections got {", ".join(map(str, senders))} different external senders.',
    )
    run.note(f'The external sender came before the session description on {early} of {len(links)} connections.')
    run.assume('dave-proposals', not proposals, f'{proposals} connections got proposals before the bot was in the group.')
    run.note(f'Transition numbers of commits and welcomes: {", ".join(str(number) for number in sorted(transitions))}.')
