"""FFmpeg sources, with a Python program in place of ffmpeg. The names are those of specs/audio-player."""

import asyncio
import contextlib
import gc
import random
import shlex
import shutil
import subprocess
import sys
import threading
import time

import pytest

import discord
from discord.oggparse import OggStream

from audio_rig import HANG, PATIENCE, given, rig, until


def child(code, source='-', cls=discord.FFmpegPCMAudio, **kwargs):
    """A real FFmpegAudio source whose child process runs this Python code."""
    code = 'import os,sys,time;' + code
    return cls(source, executable=sys.executable, before_options='-S -c ' + shlex.quote(code), **kwargs)


def signal_read(source):
    """An event that is set when somebody is about to read from this source."""
    reading, real = threading.Event(), source.read

    def read():
        reading.set()
        return real()

    source.read = read
    return reading


# StuckRead: stop() during a read() that doesn't return, because ffmpeg waits for a dead network stream.


@pytest.mark.parametrize('volume', [False, True])
def test_stop_ends_a_player_whose_ffmpeg_stalled(rig, volume):
    source = child('time.sleep(60)', 'audio.mp3')
    process, reading = source._process, signal_read(source)
    rig.play(discord.PCMVolumeTransformer(source) if volume else source)
    given(reading.wait(PATIENCE))
    rig.vc.stop()
    ended = until(lambda: rig.ended, HANG)
    alive = process.poll() is None
    process.kill()
    assert ended and not alive, 'the player is stuck in read(): no after callback, and the child process stays'
    assert rig.ended == [('audio', None)]


def test_stop_in_the_middle_of_an_ogg_page_is_not_an_error(rig):
    """The end of the child cuts the page short, which OggStream reports by raising."""
    code = "sys.stdout.buffer.write(b'OggS'+bytes(10));sys.stdout.flush();time.sleep(60)"
    source = child(code, 'audio.mp3', cls=discord.FFmpegOpusAudio)
    process, stdout, in_page = source._process, source._stdout, threading.Event()

    class Output:
        def read(self, size):
            if size != 4:  # OggStream has read the 4 bytes 'OggS', and wants the rest of the header.
                in_page.set()
            return stdout.read(size)

    source._packet_iter = OggStream(Output()).iter_packets()
    rig.play(source)
    given(in_page.wait(PATIENCE))
    rig.vc.stop()
    ended = until(lambda: rig.ended, HANG)
    process.kill()
    assert ended, 'the player is stuck in read()'
    assert rig.ended == [('audio', None)], f'an intentional stop gave after an error: {rig.ended[0][1]!r}'


def test_stop_survives_a_half_built_source(rig):
    class Half(discord.FFmpegPCMAudio):
        def __init__(self):
            pass

        def read(self):
            return bytes(3840)

        def cleanup(self):
            pass

    player = rig.play(Half())
    assert rig.is_sending(player)
    rig.vc.stop()
    player.join(PATIENCE)
    assert rig.ended == [('audio', None)]


# CleanupBeforeSpawn: the arguments are refused before there is a child process.


def test_a_refused_source_is_collected_quietly(monkeypatch):
    unraisable = []
    monkeypatch.setattr(sys, 'unraisablehook', lambda args: unraisable.append(repr(args.exc_value)))
    with contextlib.suppress(TypeError):
        discord.FFmpegPCMAudio('audio.mp3', pipe=True)
    gc.collect()
    assert not unraisable, unraisable


# ExitRace: the output of ffmpeg ends a moment before the process does.


def after_playing(rig, source):
    """The error that the after callback gets."""
    rig.play(source)
    given(until(lambda: rig.ended))
    return rig.ended[0][1]


def test_a_failure_is_reported_even_if_the_child_exits_after_its_output_ends(rig, tmp_path):
    gate = tmp_path / 'gate'
    code = f'os.close(1)\nwhile not os.path.exists({str(gate)!r}): time.sleep(0.01)\nos._exit(1)'
    source = child(code, 'audio.mp3')
    process = source._process
    poll, wait = process.poll, process.wait

    def look():  # The child exits right after the library has looked.
        result = poll()
        gate.touch()
        return result

    def wait_for_exit(timeout=None):
        gate.touch()
        return wait(timeout)

    process.poll, process.wait = look, wait_for_exit
    error = after_playing(rig, source)
    assert isinstance(error, discord.FFmpegProcessError), f'the child failed, but after got {error!r}'


def test_stop_ends_the_wait_for_a_child_that_outlives_its_output(rig):
    source = child('os.close(1);time.sleep(60)', 'audio.mp3')
    process, waiting = source._process, threading.Event()
    wait = process.wait

    def wait_for_exit(timeout=None):
        waiting.set()
        return wait(timeout)

    process.wait = wait_for_exit
    rig.play(source)
    given(waiting.wait(PATIENCE))
    assert not rig.ended
    rig.vc.stop()
    ended = until(lambda: rig.ended, HANG)
    alive = process.poll() is None
    process.kill()
    assert ended and not alive, 'the player waits for a child that nobody ends'
    assert rig.ended == [('audio', None)]


def test_a_failure_is_reported_if_the_child_is_already_gone(rig):
    source = child('os._exit(1)', 'audio.mp3')
    source._process.wait()
    assert isinstance(after_playing(rig, source), discord.FFmpegProcessError)


# ReaderSpins: the thread that copies the messages of ffmpeg to the user's object.


def test_the_stderr_reader_ends_with_the_child():
    class Sink:
        empty = 0

        def write(self, data):
            self.empty += not data

    sink = Sink()
    source = child('pass', 'audio.mp3', stderr=sink)
    source._process.wait()
    until(lambda: sink.empty > 100 or not source._pipe_reader_thread.is_alive())
    alive, empty = source._pipe_reader_thread.is_alive(), sink.empty
    source.cleanup()
    assert not alive, f'the child is gone, but the reader thread keeps a CPU busy: {empty} empty writes so far'


# HelperOwnsSource: a source with a helper thread is dropped.


class Stream:
    """The user's input stream."""

    def __init__(self, blocks=(), error=None):
        self.blocks = list(blocks)
        self.error = error
        self.reading = threading.Event()
        self.release = threading.Event()

    def read(self, size):
        if self.blocks:
            return self.blocks.pop(0)
        if self.error:
            raise self.error
        self.reading.set()
        self.release.wait(PATIENCE)
        return b''


@pytest.mark.parametrize('helper', ['none', 'writer', 'reader'])
def test_a_dropped_source_takes_its_child_with_it(helper):
    class Sink:
        def write(self, data):
            pass

    code = 'print("x",file=sys.stderr);time.sleep(60)'
    kwargs = {'none': {}, 'writer': {'pipe': True}, 'reader': {'stderr': Sink()}}[helper]
    source = child(code, Stream([b'x' * 10_000_000]) if helper == 'writer' else 'audio.mp3', **kwargs)
    process = source._process
    threads = [t for t in (source._pipe_writer_thread, source._pipe_reader_thread) if t is not None]
    given(len(threads) == (helper != 'none'))
    del source
    gc.collect()
    gone = until(lambda: process.poll() is not None and not any(t.is_alive() for t in threads), HANG)
    process.kill()
    assert gone, 'nobody can reach the source any more, but its child process and thread go on'


# WriterCrash: the thread that copies the user's stream to ffmpeg, when ffmpeg is gone.


@pytest.fixture
def crashes(monkeypatch):
    """The unhandled exceptions of threads."""
    crashes = []
    monkeypatch.setattr(threading, 'excepthook', lambda args: crashes.append(repr(args.exc_value)))
    return crashes


def test_a_child_that_quits_early_does_not_crash_the_writer(crashes):
    """The last small block is still in the BufferedWriter; close() flushes it into a broken pipe."""
    spawned = threading.Event()

    class Last:
        blocks = [b'x']

        def read(self, size):
            spawned.wait(PATIENCE)
            if self.blocks:
                return self.blocks.pop()
            source._process.wait()
            return b''

    source = child('os._exit(0)', Last(), pipe=True)
    spawned.set()
    source._pipe_writer_thread.join(PATIENCE)
    source.cleanup()
    assert not crashes, f'unhandled in the writer thread: {crashes[0]}'


def test_cleanup_does_not_crash_the_writer(crashes):
    stream = Stream()
    source = child('time.sleep(60)', stream, pipe=True)
    writer = source._pipe_writer_thread
    given(stream.reading.wait(PATIENCE))
    source.cleanup()
    stream.release.set()
    writer.join(PATIENCE)
    assert not crashes, f'unhandled in the writer thread: {crashes[0]}'


# StreamError: reading the user's stream fails.


def test_an_input_stream_error_ends_the_audio_and_reaches_after(rig, crashes):
    code = 'd=sys.stdin.buffer.read();sys.stdout.buffer.write(d);sys.stdout.flush()'
    source = child(code, Stream([bytes(3840 * 3)], ConnectionResetError('stream lost')), pipe=True)
    process, writer = source._process, source._pipe_writer_thread
    player = rig.play(source)
    given(until(lambda: not writer.is_alive()))
    # Unless the writer has closed the child's input, nobody will: the child waits for more, and the player for the child.
    ended = until(lambda: rig.ended, HANG)
    process.kill()
    assert ended, 'the input stream failed, and playback waits forever for a child that waits forever for input'
    assert rig.senders().count(player) >= 3
    assert isinstance(rig.ended[0][1], ConnectionResetError), f'after got {rig.ended[0][1]!r}'
    assert not crashes


def test_a_stream_that_keeps_its_error_does_not_keep_the_source(crashes):
    """The traceback of the error leads to the frame of the writer thread."""
    stream = Stream(error=ConnectionResetError('stream lost'))
    # The child writes more than the pipe holds, so it can't end by itself.
    source = child('sys.stdin.buffer.read();sys.stdout.buffer.write(bytes(10_000_000))', stream, pipe=True)
    process, writer = source._process, source._pipe_writer_thread
    writer.join(PATIENCE)
    given(stream.error.__traceback__ is not None and source._current_error is stream.error)
    del source
    gc.collect()
    gone = until(lambda: process.poll() is not None, HANG)
    process.kill()
    assert gone, 'nobody can reach the source any more, but its child process goes on'
    assert not crashes


@pytest.mark.skipif(not shutil.which('ffmpeg'), reason='needs ffmpeg')
@pytest.mark.parametrize('cls', [discord.FFmpegPCMAudio, discord.FFmpegOpusAudio])
def test_real_ffmpeg(rig, cls):
    class Noise:
        def read(self, size):
            return bytes(min(size, 8192))

    raw = '-f s16le -ar 48000 -ac 2'
    # Told to stop early, with input left: a normal end, not a failure.
    for _ in range(3):
        source = cls(Noise(), pipe=True, before_options=raw, options='-t 0.1')
        helper = source._pipe_writer_thread
        rig.ended.clear()
        rig.play(source)
        assert until(lambda: rig.ended == [('audio', None)]), rig.ended
        assert until(lambda: not helper.is_alive())
    # Stopped at any moment, such as in the middle of an Ogg page: no error either.
    for _ in range(8):
        source = cls(Noise(), pipe=True, before_options=raw)
        process, helper = source._process, source._pipe_writer_thread
        rig.ended.clear()
        rig.play(source)
        time.sleep(random.random() / 5)
        rig.vc.stop()
        assert until(lambda: rig.ended == [('audio', None)]), rig.ended
        assert until(lambda: process.poll() is not None and not helper.is_alive())
    # A failure is one.
    rig.ended.clear()
    rig.play(cls('no-such-file.mp3'))
    assert until(lambda: rig.ended)
    assert isinstance(rig.ended[0][1], discord.FFmpegProcessError)


# HiddenError: the source is inside a PCMVolumeTransformer.


def test_a_failure_is_reported_through_a_volume_transformer(rig):
    source = child('os._exit(1)', 'audio.mp3')
    source._process.wait()
    error = after_playing(rig, discord.PCMVolumeTransformer(source))
    assert isinstance(error, discord.FFmpegProcessError), f'the child failed, but after got {error!r}'


# FFmpegOpusAudio.probe() asks ffprobe or the given function about the file, and after an error ffmpeg. All run in a thread.


@pytest.fixture
def probes(monkeypatch):
    """The processes that probe() starts. They hang, as with a dead network stream, and the time limit is half a second."""
    started = []

    class Hanging(subprocess.Popen):
        def __init__(self, args, **kwargs):
            self.program = args[0]
            self.limits = []  # The timeout of each communicate(). After a kill there is one without a limit.
            super().__init__([sys.executable, '-S', '-c', 'import time;time.sleep(60)'], **kwargs)
            started.append(self)

        def communicate(self, input=None, timeout=None):
            self.limits.append(timeout)
            return super().communicate(input, 0.5 if len(self.limits) == 1 else timeout)

    monkeypatch.setattr(subprocess, 'Popen', Hanging)
    yield started
    for process in started:
        process.kill()
        process.wait()


@pytest.mark.parametrize('method, programs', [('native', ['ffprobe', 'ffmpeg']), ('fallback', ['ffmpeg'])])
def test_a_probe_that_times_out_leaves_no_process(probes, method, programs):
    assert asyncio.run(discord.FFmpegOpusAudio.probe('audio.mp3', method=method)) == (None, None)
    assert [process.program for process in probes] == programs
    assert [process.limits[0] for process in probes] == [20] * len(programs)
    assert [process.returncode is not None for process in probes] == [True] * len(programs), 'a process was left behind'


@pytest.mark.parametrize('during', ['probe', 'fallback'])
@pytest.mark.parametrize('call', ['probe', 'from_probe'])
def test_a_cancelled_probe_ends(monkeypatch, during, call):
    """It raises CancelledError at once, and doesn't try the fallback."""
    entered, release, calls = threading.Event(), threading.Event(), []

    def work(name):
        calls.append(name)
        if name != during:
            raise OSError('no ffprobe')
        entered.set()
        release.wait(PATIENCE)
        return 'aac', 192

    async def main():
        task = asyncio.create_task(getattr(discord.FFmpegOpusAudio, call)('audio.mp3', method=lambda *_: work('probe')))
        given(await asyncio.to_thread(entered.wait, PATIENCE))
        task.cancel()
        try:
            await asyncio.wait([task], timeout=HANG)
            return task.cancelled(), list(calls)
        finally:
            release.set()

    monkeypatch.setattr(discord.FFmpegOpusAudio, '_probe_codec_fallback', lambda *_: work('fallback'))
    monkeypatch.setattr(discord.FFmpegOpusAudio, '__init__', lambda *_, **options: pytest.fail('the audio was made'))
    monkeypatch.setattr(discord.FFmpegOpusAudio, '__del__', lambda _: None)
    assert asyncio.run(main()) == (True, ['probe', 'fallback'][: 1 + (during == 'fallback')])


def test_a_timeout_around_a_probe_is_noticed(probes):
    """asyncio.wait_for() cancels the probe. That started the fallback instead, and the timeout was forgotten."""

    async def main():
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(discord.FFmpegOpusAudio.probe('audio.mp3'), 0.1)

    asyncio.run(main())
    assert [process.program for process in probes] == ['ffprobe']


@pytest.mark.skipif(not shutil.which('ffmpeg') or not shutil.which('ffprobe'), reason='needs ffmpeg')
@pytest.mark.parametrize('method', ['native', 'fallback'])
def test_probe_with_real_ffmpeg(tmp_path, method):
    file = tmp_path / 'audio.wav'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'anullsrc', '-t', '0.1', file], check=True)
    codec, bitrate = asyncio.run(discord.FFmpegOpusAudio.probe(str(file), method=method))
    assert codec == 'pcm_s16le' and bitrate
