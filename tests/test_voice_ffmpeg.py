"""FFmpeg sources, with a Python program in place of ffmpeg. The names are those of specs/audio-player."""

import contextlib
import gc
import shlex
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
