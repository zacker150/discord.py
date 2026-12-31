"""A real client that plays audio in a call with the voice server of tests/fakes. Besides Discord, only libopus is fake.

The tests hold a thread at a chosen point with an event, and let another one run until it has finished or waits for a lock.
So each of them forces one order of events, on a fast machine and on a busy one.
"""

import asyncio
import threading
import time

import pytest

from discord import SpeakingState, opus
from discord.gateway import DiscordVoiceWebSocket
from discord.player import AudioPlayer, AudioSource

from fakes import clock
from fakes.voice import Call

OPUS_FRAME = b'\xfc' + b'o' * 60
PCM_FRAME = b'\x00' * 3840
PATIENCE = 30  # For things that must happen. The machine may be busy.
HANG = 5  # After this long, something that should take milliseconds counts as stuck.


def until(condition, timeout=PATIENCE):
    """Wait for a condition; return whether it came true."""
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.002)
    return True


def given(ok, what='this is needed for the test, and did not happen'):
    """Like assert, for what comes before the point that a test is about."""
    if not ok:
        raise RuntimeError(what)


def waits(condition):
    """Whether a thread is inside wait() of this threading.Condition."""
    return bool(getattr(condition, '_waiters', None))


class WatchedLock(threading.Condition):
    """Stands in for a lock of the VoiceClient, and notes which threads found it taken."""

    def __init__(self):
        super().__init__()
        self.waited = []

    def __enter__(self):
        if not self.acquire(blocking=False):
            self.waited.append(threading.current_thread())
            self.acquire()
        return True

    def from_now(self, thread):
        """Returns a function that tells whether this thread has found the lock taken since now."""
        mark = len(self.waited)
        return lambda: thread in self.waited[mark:]


class GatedEvent(threading.Event):
    """An event that can hold a thread at one of its methods: before set() and clear(), and after is_set()."""

    def __init__(self, is_set=False):
        super().__init__()
        self.gates = {}
        if is_set:
            self.set()

    def arm(self, method, who):
        """Hold the first thread for which who(thread) is true. Returns the events "it is there" and "let it go"."""
        self.gates[method] = (who, threading.Event(), threading.Event())
        return self.gates[method][1:]

    def pass_gate(self, method):
        gate = self.gates.get(method)
        if gate and gate[0](threading.current_thread()):
            del self.gates[method]
            gate[1].set()
            gate[2].wait(PATIENCE)

    def set(self):
        self.pass_gate('set')
        super().set()

    def clear(self):
        self.pass_gate('clear')
        super().clear()

    def is_set(self):
        result = super().is_set()
        self.pass_gate('is_set')
        return result


class Encoder:
    """Stands in for libopus, which the machine may not have. Keeps the start of the frame, to tell sources apart."""

    SAMPLES_PER_FRAME = opus.Encoder.SAMPLES_PER_FRAME

    def __init__(self, **_):
        pass

    def encode(self, data, samples):
        assert len(data) == samples * 4, f'libopus is told to read {samples * 4} bytes from a {len(data)} byte buffer'
        return data[:60]


class Gate(asyncio.Event):
    """An open gate that knows how many wait for it once it is closed."""

    def __init__(self):
        super().__init__()
        self.set()
        self.waiting = 0

    async def wait(self):
        self.waiting += 1
        try:
            return await super().wait()
        finally:
            self.waiting -= 1


class Rig:
    """The call runs on an event loop in a thread of its own, as the tests block theirs."""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.loop_thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.loop_thread.start()
        self.sent = []  # (thread, packet)
        self.on_send = lambda packet: None
        self.on_speak = lambda state: None  # Called on the thread that wants to say so
        self.ended = []  # (name, error) from the after callbacks
        self.run(self.start())

    async def start(self):
        self.call = Call(memory=True, legacy=True, peer_version=0)
        self.gate = self.call.gates['open'] = Gate()
        await self.call.__aenter__()
        self.vc, self.state = self.call.bot, self.call.state
        self.state.send_packet = self.send_packet
        self.connections = 0
        handshake = self.state._handshake_websocket

        async def counted():
            await handshake()
            self.connections += 1

        self.state._handshake_websocket = counted
        await self.call.join()

    def send_packet(self, packet):
        """Stands in for the UDP socket, which leads nowhere in memory. The server checks the packet and its nonce."""
        self.on_send(packet)
        source = self.call.rules.source or ('', 0)
        self.loop.call_soon_threadsafe(self.call.datagram_received, bytes(packet), source)
        self.sent.append((threading.current_thread(), packet))

    def run(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(PATIENCE)

    def lose_connection(self):
        """The voice server hangs up, and doesn't answer when the library reconnects."""

        async def lost():
            self.gate.clear()
            self.call.link.end(4006)
            await clock.until(lambda: self.gate.waiting)

        self.run(lost())

    def refuse_connection(self):
        """The library's attempt to reconnect fails. It begins the next one, which gets no answer either."""

        async def refused():
            self.call.refuse.append(503)
            self.gate.set()
            self.gate.clear()
            await clock.until(lambda: not self.call.refuse and self.gate.waiting)

        self.run(refused())

    def connect(self):
        """The voice server answers again. Returns once the connection has been up."""

        async def connected():
            before = self.connections
            self.gate.set()
            await clock.until(lambda: self.connections > before)

        self.run(connected())

    def waits_for_connection(self):
        """Whether a player is waiting for the connection."""
        return waits(getattr(self.vc, '_player_lock', None)) or waits(self.state._connected._cond)

    @property
    def speaking(self):
        self.run(asyncio.sleep(0))  # Everything that was posted before this has run then.
        return SpeakingState([0, *self.call.rules.speaking][-1]).name

    def play(self, source, name='audio'):
        self.vc.play(source, after=lambda error: self.ended.append((name, error)))
        return self.vc._player

    def pause(self):
        """Pause, and wait until the player has sent its silence and sleeps."""
        player = self.vc._player
        self.vc.pause()
        given(until(lambda: waits(player._resumed._cond)))

    def senders(self):
        return [thread for thread, _ in list(self.sent)]

    def is_sending(self, player, frames=3):
        """Whether the player goes on sending from now."""
        mark = len(self.sent)
        return until(lambda: self.senders()[mark:].count(player) >= frames, HANG)

    def close(self):
        self.on_send = lambda packet: None
        self.on_speak = lambda state: None
        players = [thread for thread in threading.enumerate() if isinstance(thread, AudioPlayer)]
        for player in players:
            player._end.set()
            player._resumed.set()
        lock = getattr(self.vc, '_player_lock', None)
        if isinstance(lock, threading.Condition):
            with lock:
                lock.notify_all()
        self.state._connected.set()
        for player in players:
            player.join(HANG)
        self.run(asyncio.sleep(0))  # What the players posted last has run then.
        try:
            self.run(self.call.__aexit__(None, None, None))
        finally:
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.loop_thread.join(PATIENCE)
            self.loop.close()


@pytest.fixture
def rig(monkeypatch):
    monkeypatch.setattr(opus, 'Encoder', Encoder)
    monkeypatch.setattr('discord.voice_state.ExponentialBackoff.delay', lambda _: 0)
    rig = Rig()
    real = DiscordVoiceWebSocket.speak

    def speak(ws, state=SpeakingState.voice):
        if threading.current_thread() is not rig.loop_thread:
            rig.on_speak(state)
        return real(ws, state)

    monkeypatch.setattr(DiscordVoiceWebSocket, 'speak', speak)
    yield rig
    rig.close()


class Source(AudioSource):
    """Endless audio, or `frames` of it. While `hold` is set, read() blocks as a slow source does."""

    def __init__(self, frames=None, opus=True, on_is_opus=None):
        self.frames = frames
        self.opus = opus
        self.on_is_opus = on_is_opus
        self.reads = 0
        self.cleanups = 0
        self.hold = False
        self.held = threading.Event()
        self.release = threading.Event()

    def read(self):
        self.reads += 1
        if self.hold:
            self.held.set()
            self.release.wait(PATIENCE)
        if self.frames is not None:
            if self.frames == 0:
                return b''
            self.frames -= 1
        return OPUS_FRAME if self.opus else PCM_FRAME

    def is_opus(self):
        if self.on_is_opus is not None:
            self.on_is_opus()
        return self.opus

    def cleanup(self):
        self.cleanups += 1

    def hold_read(self):
        """Block the player inside read()."""
        self.hold = True
        given(self.held.wait(PATIENCE), 'the player never read')

    def let_go(self):
        self.hold = False
        self.release.set()
