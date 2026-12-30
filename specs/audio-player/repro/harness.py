"""A real VoiceClient, VoiceConnectionState and AudioPlayer. Only the websocket and the UDP socket are fake."""

import asyncio
import contextlib
import shlex
import sys
import threading
import time
import types

import discord
from discord.voice_client import VoiceClient
from discord.voice_state import ConnectionFlowState

OPUS_FRAME = b'\xfc' + b'o' * 60
PCM_FRAME = b'\x00' * 3840
PATIENCE = 20  # For things that must happen. The machine may be busy.
HANG = 1.5  # How long something that should take milliseconds may take before we call it stuck.


def until(condition, timeout=PATIENCE):
    """Wait for a condition; return whether it came true."""
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.002)
    return True


class WatchedLock(threading.Condition):
    """Stands in for a lock of the patched VoiceClient, and notes which threads found it taken.

    A test can then wait for "this thread has finished, or is waiting for the lock" instead of for some time.
    """

    def __init__(self):
        super().__init__()
        self.waited = []

    def __enter__(self):
        if not self.acquire(blocking=False):
            self.waited.append(threading.current_thread())
            self.acquire()
        return True


class FakeWebSocket:
    def __init__(self, rig):
        self.rig = rig
        self.states = []

    def speak(self, state):
        # AudioPlayer calls this on its own thread, so a hook here can hold that thread exactly at that point.
        self.rig.on_speak(state)

        async def send():
            self.states.append(state.name)

        return send()

    async def close(self, code=1000):
        await asyncio.sleep(0)


class FakeSocket:
    def __init__(self, rig):
        self.rig = rig

    def sendall(self, packet):
        self.rig.on_send(packet)
        self.rig.sent.append((threading.current_thread(), packet))

    def close(self):
        pass


class Rig:
    def __init__(self, timeout=30.0):
        self.loop = asyncio.new_event_loop()
        self.loop_thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.loop_thread.start()
        self.sent = []
        self.on_send = lambda packet: None
        self.on_speak = lambda state: None
        self.ended = []  # (name, error) from the after callbacks
        guild = types.SimpleNamespace(id=1, voice_client=None, me=types.SimpleNamespace(voice=None))
        guild.change_voice_state = self.change_voice_state
        channel = types.SimpleNamespace(id=10, guild=guild, _get_voice_client_key=lambda: (1, 'guild_id'))
        connection = types.SimpleNamespace(loop=self.loop, user=None, _remove_voice_client=lambda key: None)
        self.vc = VoiceClient(types.SimpleNamespace(loop=self.loop, _connection=connection), channel)
        self.state = self.vc._connection
        self.state.timeout = timeout
        self.state.mode = 'aead_xchacha20_poly1305_rtpsize'
        self.state.secret_key = [1] * 32
        self.state.ssrc = 1
        self.connect()

    async def change_voice_state(self, **_):
        await asyncio.sleep(0)

    def run(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(PATIENCE)

    def connect(self):
        async def connected():
            self.state.ws = FakeWebSocket(self)
            self.state.socket = FakeSocket(self)
            self.state.ws.states.append('none')  # As load_secret_key does.
            self.state.state = ConnectionFlowState.connected

        self.run(connected())

    def lose_connection(self):
        async def lost():
            self.state.state = ConnectionFlowState.disconnected

        self.run(lost())

    @property
    def speaking(self):
        self.run(asyncio.sleep(0.02))  # Let everything posted so far run.
        return self.state.ws.states[-1]

    def play(self, source, name='song'):
        self.vc.play(source, after=lambda error: self.ended.append((name, error)))
        return self.vc._player

    def senders(self):
        return [thread for thread, _ in list(self.sent)]

    def is_sending(self, player, frames=3):
        """Whether the player goes on sending from now."""
        mark = len(self.sent)
        return until(lambda: self.senders()[mark:].count(player) >= frames, HANG)

    def close(self):
        self.on_send = lambda packet: None
        self.on_speak = lambda state: None
        for thread in threading.enumerate():
            if isinstance(thread, discord.player.AudioPlayer):
                thread._end.set()
                thread._resumed.set()
        self.state._connected.set()
        self.state._socket_reader.stop()
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.loop_thread.join(PATIENCE)


class Source(discord.AudioSource):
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
        assert self.held.wait(PATIENCE), 'setup: the player never read'

    def let_go(self):
        self.hold = False
        self.release.set()


def child(code, source='-', cls=discord.FFmpegPCMAudio, **kwargs):
    """A real FFmpegAudio source whose child process is a Python program in place of ffmpeg."""
    code = 'import os,sys,time;' + code
    return cls(source, executable=sys.executable, before_options='-S -c ' + shlex.quote(code), **kwargs)


@contextlib.contextmanager
def thread_crashes():
    crashes = []
    previous, threading.excepthook = threading.excepthook, crashes.append
    try:
        yield crashes
    finally:
        threading.excepthook = previous
