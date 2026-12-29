"""Checks of proposed.patch beyond the bugs: user code at every point where it runs, subclasses, and a stress test.

Run these with the patch applied. Without it, several of them fail too.
"""

import gc
import random
import shutil
import threading
import time

import pytest

import discord
from discord.voice_client import VoiceClient

from harness import HANG, OPUS_FRAME, PATIENCE, Rig, Source, child, until


@pytest.fixture
def rig():
    rig = Rig()
    yield rig
    rig.close()


def is_free(lock):
    """Whether another thread can take the lock now."""
    result = []

    def take():
        result.append(lock.acquire(timeout=0.5) if hasattr(lock, 'acquire') else True)
        if result[0]:
            lock.release()

    thread = threading.Thread(target=take)
    thread.start()
    thread.join()
    return result[0]


@pytest.mark.parametrize('where', ['player thread', 'loop'])
@pytest.mark.parametrize('what', ['play', 'stop', 'pause', 'resume', 'source', 'disconnect'])
def test_after_may_call_anything(rig, what, where):
    done = []
    following = Source()

    async def on_loop():
        if what == 'disconnect':
            await rig.vc.disconnect()
        else:
            call()

    def call():
        if what == 'play':
            rig.vc.play(following)
        elif what == 'source':
            with pytest.raises(ValueError):
                rig.vc.source = following
        else:
            getattr(rig.vc, what)()

    def after(error):
        if where == 'loop' or what == 'disconnect':
            rig.run(on_loop())
        else:
            call()
        done.append(error)

    first = Source(frames=3)
    rig.vc.play(first, after=after)
    old = rig.vc._player
    assert until(lambda: done, 5) and until(lambda: not old.is_alive(), 5)
    assert done == [None] and first.cleanups
    assert rig.vc.is_playing() == (what == 'play')
    if what == 'play':
        assert rig.is_sending(rig.vc._player)


@pytest.mark.parametrize('method', ['read', 'is_opus', 'cleanup', 'after'])
def test_user_code_runs_without_our_locks_and_may_raise(rig, method):
    held = []

    def check():
        if isinstance(threading.current_thread(), discord.player.AudioPlayer):
            held.append(not (is_free(rig.vc._player_lock) and is_free(rig.vc._send_lock)))
            raise RuntimeError('from user code')

    source = Source()
    if method == 'after':
        rig.vc.play(source, after=lambda error: check())
        rig.vc.stop()
    else:
        real = getattr(source, method)
        setattr(source, method, lambda: (check(), real())[1])
        player = rig.play(source)
        if method == 'cleanup':
            rig.vc.stop()
            player.join(PATIENCE)
        else:
            assert until(lambda: rig.ended)
            assert 'from user code' in str(rig.ended[0][1])
    assert until(lambda: held) and not any(held)
    assert until(lambda: not rig.vc.is_playing())
    rig.play(Source(), 'next')  # Nothing is left locked.
    assert until(lambda: rig.is_sending(rig.vc._player))


def test_a_replaced_source_is_cleaned_up_without_our_locks(rig):
    free = []

    class Last(discord.AudioSource):
        def read(self):
            return OPUS_FRAME

        def is_opus(self):
            return True

        def cleanup(self):
            free.append(is_free(rig.vc._player_lock))

    rig.play(Last())
    for _ in range(20):
        rig.vc.source = Last()
        gc.collect()
        time.sleep(random.random() / 50)
    rig.vc.stop()
    assert until(lambda: len(free) >= 20)
    assert all(free)


def test_a_source_replaced_during_a_pause_is_cleaned_up_at_once(rig):
    cleaned = threading.Event()

    class Last(Source):
        def cleanup(self):
            cleaned.set()

    rig.play(Last())
    assert until(lambda: rig.sent)
    rig.vc.pause()
    time.sleep(0.2)
    rig.vc.source = Source()
    gc.collect()
    assert cleaned.wait(HANG)


def test_playback_survives_a_connection_that_is_lost_again_at_once(rig):
    player = rig.play(Source())
    assert until(lambda: rig.sent)
    rig.lose_connection()
    time.sleep(0.2)

    real, armed = rig.vc.is_connected, [True]

    def is_connected():
        connected = real()
        if connected and armed and isinstance(threading.current_thread(), discord.player.AudioPlayer):
            armed.clear()
            rig.lose_connection()  # Right after the player saw the connection come up.
        return connected

    rig.vc.is_connected = is_connected
    rig.connect()
    assert until(lambda: not armed)
    assert not until(lambda: rig.ended, 0.3)
    rig.connect()
    assert rig.is_sending(player)


def test_play_fails_cleanly_when_no_thread_can_start(rig, monkeypatch):
    def fail(self):
        raise RuntimeError("can't start new thread")

    with monkeypatch.context() as patch:
        patch.setattr(discord.player.AudioPlayer, 'start', fail)
        with pytest.raises(RuntimeError):
            rig.vc.play(Source())
    assert not rig.vc.is_playing()
    rig.play(Source())
    assert rig.is_sending(rig.vc._player)


def test_a_client_subclass_may_stop_while_sending(rig):
    class Client(VoiceClient):
        def send_audio_packet(self, data, *, encode=True):
            super().send_audio_packet(data, encode=encode)
            if len(rig.sent) == 3:
                self.stop()

    rig.vc.__class__ = Client
    rig.play(Source())
    assert until(lambda: rig.ended == [('song', None)], 5)


def test_stop_survives_a_half_built_source(rig):
    class Half(discord.FFmpegPCMAudio):
        def __init__(self):
            pass

        def read(self):
            return bytes(3840)

    player = rig.play(Half())
    assert rig.is_sending(player)
    rig.vc.stop()
    player.join(PATIENCE)
    assert rig.ended == [('song', None)]


def test_stop_reaches_ffmpeg_through_a_volume_transformer(rig):
    ffmpeg = child('time.sleep(60)', 'song.mp3')
    process = ffmpeg._process
    rig.play(discord.PCMVolumeTransformer(ffmpeg))
    time.sleep(0.3)
    rig.vc.stop()
    assert until(lambda: rig.ended == [('song', None)], 5) and until(lambda: process.poll() is not None, 5)


@pytest.mark.skipif(not shutil.which('ffmpeg'), reason='needs ffmpeg')
@pytest.mark.parametrize('cls', [discord.FFmpegPCMAudio, discord.FFmpegOpusAudio])
def test_real_ffmpeg(rig, cls):
    class Noise:
        def read(self, size):
            return bytes(min(size, 8192))

    raw = '-f s16le -ar 48000 -ac 2'
    # Told to stop early, with input left: a normal end, not a failure.
    for _ in range(5):
        source = cls(Noise(), pipe=True, before_options=raw, options='-t 0.1')
        helpers = [source._pipe_writer_thread]
        rig.ended.clear()
        rig.play(source)
        assert until(lambda: rig.ended == [('song', None)]), rig.ended
        assert until(lambda: not any(t.is_alive() for t in helpers))
    # Stopped at any moment, such as in the middle of an Ogg page: no error either.
    for _ in range(10):
        source = cls(Noise(), pipe=True, before_options=raw)
        process, helper = source._process, source._pipe_writer_thread
        rig.ended.clear()
        rig.play(source)
        time.sleep(random.random() / 5)
        rig.vc.stop()
        assert until(lambda: rig.ended == [('song', None)]), rig.ended
        assert until(lambda: process.poll() is not None and not helper.is_alive())
    # A failure is one.
    rig.ended.clear()
    rig.play(cls('no-such-file.mp3'))
    assert until(lambda: rig.ended)
    assert isinstance(rig.ended[0][1], discord.FFmpegProcessError)


def test_stress(rig):
    """Three threads, `after` callbacks and outages, at random, for some seconds."""
    seconds, songs, failures = 8, [], []
    deadline = time.monotonic() + seconds
    allowed = (discord.ClientException, ValueError)  # already playing, not connected, not playing anything

    class Song(Source):
        def __init__(self):
            super().__init__(frames=random.choice([0, 1, 3, 10, 1000]), opus=random.random() < 0.5)
            self.owner = None

    def play(depth=0):
        song, afters = Song(), []

        def after(error):
            afters.append(error)
            if error is not None:
                failures.append(error)
            if depth < 3 and random.random() < 0.5:
                attempt(lambda: play(depth + 1))

        rig.vc.play(song, after=after)
        songs.append((song, afters))

    def swap():
        rig.vc.source = Song()

    def attempt(call):
        try:
            call()
        except allowed:
            pass
        except Exception as exc:
            failures.append(exc)

    def user():
        while time.monotonic() < deadline:
            attempt(random.choice([play, play, swap, rig.vc.stop, rig.vc.pause, rig.vc.resume]))
            time.sleep(random.random() / 100)

    threads = [threading.Thread(target=user) for _ in range(3)]
    for thread in threads:
        thread.start()
    while time.monotonic() < deadline:
        rig.lose_connection()
        time.sleep(random.random() / 20)
        rig.connect()
        time.sleep(random.random() / 5)
    for thread in threads:
        thread.join()

    def players():
        rig.vc.stop()  # Again and again, because `after` may have played one more song. It must reach them all.
        return [t for t in threading.enumerate() if isinstance(t, discord.player.AudioPlayer)]

    assert until(lambda: not players(), 5), f'{len(players())} players are left behind'
    assert not failures, failures[:3]
    assert len(songs) > 20
    assert all(len(afters) == 1 for _, afters in songs)
    nonces = [bytes(packet[-4:]) for _, packet in rig.sent]
    assert len(set(nonces)) == len(nonces)
    rig.connect()
    assert rig.speaking == 'none'
