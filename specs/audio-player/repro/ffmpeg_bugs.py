"""FFmpegAudio with a Python program in place of ffmpeg. See player_bugs.py for how to read the results."""

import gc
import io
import sys
import threading
import time

import pytest

import discord
from discord.oggparse import OggStream

from harness import HANG, PATIENCE, Rig, child, thread_crashes, until
from player_bugs import bug, setup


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


def helpers(source):
    return [t for t in (source._pipe_writer_thread, source._pipe_reader_thread) if t is not None]


def drain(source):
    while source.read():
        pass


def in_thread(function, *args):
    thread = threading.Thread(target=function, args=args, daemon=True)
    thread.start()
    return thread


@bug('StreamError')
def test_an_input_stream_error_ends_the_song():
    with thread_crashes():
        source = child('sys.stdin.buffer.read()', Stream([b'x'], ConnectionResetError('stream lost')), pipe=True)
        process = source._process
        reader = in_thread(drain, source)
        until(lambda: not source._pipe_writer_thread.is_alive())
        # The writer is gone. Unless it closed the child's input, nobody will.
        until(lambda: not reader.is_alive() or not process.stdin.closed)
        ended = not reader.is_alive()
        process.kill()
    assert ended, 'the input stream failed, and playback waits forever for a child that waits forever for input'


@bug('StreamError')
def test_an_input_stream_error_reaches_after():
    rig = Rig()
    try:
        with thread_crashes():
            code = 'd=sys.stdin.buffer.read();sys.stdout.buffer.write(d);sys.stdout.flush()'
            source = child(code, Stream([bytes(3840 * 3)], ConnectionResetError('stream lost')), pipe=True)
            process, writer = source._process, source._pipe_writer_thread
            rig.play(source)
            until(lambda: rig.ended or (not writer.is_alive() and not process.stdin.closed))
            process.kill()
        assert rig.ended, 'the song never ends'
        assert isinstance(rig.ended[0][1], ConnectionResetError), f'after got {rig.ended[0][1]!r}'
    finally:
        rig.close()


@bug('StuckRead')
def test_stop_in_the_middle_of_an_ogg_page_is_not_an_error():
    """The end of the child cuts the page short, which OggStream reports by raising."""
    rig = Rig()
    try:
        code = "sys.stdout.buffer.write(b'OggS'+bytes(10));sys.stdout.flush();time.sleep(60)"
        source = child(code, 'song.mp3', cls=discord.FFmpegOpusAudio)
        process, stdout, in_page = source._process, source._stdout, threading.Event()

        class Output:
            def read(self, size):
                if size != 4:  # OggStream has read the 4 bytes 'OggS', and wants the rest of the header.
                    in_page.set()
                return stdout.read(size)

        source._packet_iter = OggStream(Output()).iter_packets()
        rig.play(source)
        setup(in_page.wait(PATIENCE))
        rig.vc.stop()
        ended = until(lambda: rig.ended, HANG)
        process.kill()
        assert ended, 'the player is stuck in read()'
        assert rig.ended == [('song', None)], f'an intentional stop gave after an error: {rig.ended[0][1]!r}'
    finally:
        rig.close()


@bug('HelperOwnsSource')
@pytest.mark.parametrize('helper', ['writer', 'reader'])
def test_a_dropped_source_takes_its_child_with_it(helper):
    class Sink:
        def write(self, data):
            pass

    code = 'print("x",file=sys.stderr);time.sleep(60)'
    kwargs = {'pipe': True} if helper == 'writer' else {'stderr': Sink()}
    source = child(code, Stream([b'x' * 10_000_000]) if helper == 'writer' else 'song.mp3', **kwargs)
    process, threads = source._process, helpers(source)
    del source
    gc.collect()
    gone = until(lambda: process.poll() is not None and not any(t.is_alive() for t in threads), HANG)
    process.kill()
    assert gone, 'nobody can reach the source any more, but its child process and thread go on'


def test_a_dropped_source_without_helpers_is_cleaned_up():
    """Not a bug: without a helper thread, AudioSource.__del__ kills the child."""
    source = child('time.sleep(60)', 'song.mp3')
    process = source._process
    del source
    gc.collect()
    assert until(lambda: process.poll() is not None)


@bug('WriterCrash')
def test_cleanup_does_not_crash_the_writer():
    stream = Stream()
    with thread_crashes() as crashes:
        source = child('time.sleep(60)', stream, pipe=True)
        writer = source._pipe_writer_thread
        setup(stream.reading.wait(PATIENCE))
        source.cleanup()
        stream.release.set()
        writer.join(PATIENCE)
    assert not crashes, f'unhandled in the writer thread: {crashes[0].exc_value!r}'


@bug('WriterCrash')
def test_a_child_that_quits_early_does_not_crash_the_writer():
    """The last small block is still in the BufferedWriter; close() flushes it into a broken pipe."""

    class Last(Stream):
        def read(self, size):
            if self.blocks:
                return super().read(size)
            process.wait()
            return b''

    with thread_crashes() as crashes:
        stream = Last()
        process = None
        gate = threading.Event()
        stream.read, real = (lambda size: gate.wait(PATIENCE) and real(size)), stream.read
        source = child('os._exit(0)', stream, pipe=True)
        process = source._process
        stream.blocks = [b'x']
        gate.set()
        source._pipe_writer_thread.join(PATIENCE)
        source.cleanup()
    assert not crashes, f'unhandled in the writer thread: {crashes[0].exc_value!r}'


@bug('ReaderSpins')
def test_the_stderr_reader_ends_with_the_child():
    class Sink:
        empty = 0

        def write(self, data):
            self.empty += not data

    sink = Sink()
    source = child('pass', 'song.mp3', stderr=sink)
    source._process.wait()
    until(lambda: not source._pipe_reader_thread.is_alive(), 0.5)
    alive, empty = source._pipe_reader_thread.is_alive(), sink.empty
    source.cleanup()
    assert not alive, f'the child is gone, but the reader thread keeps a CPU busy: {empty} empty writes in 0.5 s'


def play_to_the_end(source):
    rig = Rig()
    try:
        rig.play(source)
        setup(until(lambda: rig.ended))
        return rig.ended[0][1]
    finally:
        rig.close()


@bug('ExitRace')
def test_a_failure_is_reported_even_if_the_child_exits_a_moment_after_its_output_ends():
    error = play_to_the_end(child('os.close(1);time.sleep(0.5);os._exit(1)', 'song.mp3'))
    assert isinstance(error, discord.FFmpegProcessError), f'the child failed, but after got {error!r}'


@bug('HiddenError')
def test_a_failure_is_reported_through_a_volume_transformer():
    ffmpeg = child('os._exit(1)', 'song.mp3')
    ffmpeg._process.wait()
    error = play_to_the_end(discord.PCMVolumeTransformer(ffmpeg))
    assert isinstance(error, discord.FFmpegProcessError), f'the child failed, but after got {error!r}'


def test_a_plain_failure_is_reported():
    """Not a bug: an unwrapped source whose child is already gone does report it."""
    ffmpeg = child('os._exit(1)', 'song.mp3')
    ffmpeg._process.wait()
    assert isinstance(play_to_the_end(ffmpeg), discord.FFmpegProcessError)


@bug('LostStderr, a known limit: proposed.patch leaves it')
def test_the_error_quotes_stderr():
    class Sink(io.BytesIO):
        def fileno(self):
            raise OSError

        def close(self):
            pass

    sink = Sink()
    source = child('print("no such file",file=sys.stderr,flush=True);os._exit(1)', 'song.mp3', stderr=sink)
    source._process.wait()
    setup(until(lambda: b'no such file' in sink.getvalue()))
    source.read()
    error, spun = source._current_error, sink.tell()
    source.cleanup()
    assert 'no such file' in str(error), f'{error} (the text went to the other reader, {spun} bytes)'


@bug('CleanupBeforeSpawn')
def test_a_refused_source_is_collected_quietly(monkeypatch):
    unraisable = []
    monkeypatch.setattr(sys, 'unraisablehook', lambda args: unraisable.append(repr(args.exc_value)))
    try:
        discord.FFmpegPCMAudio('song.mp3', pipe=True)
    except TypeError:
        pass
    gc.collect()
    assert not unraisable, unraisable
