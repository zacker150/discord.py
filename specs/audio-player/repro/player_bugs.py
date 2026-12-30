"""Each test states what should happen, and fails on the library as it is. See ../README.md for the bug names.

xfail(strict) means: "xfailed" = the bug is reproduced; when a fix lands, the test fails until the mark is removed.
Only an AssertionError counts, and a failed setup is an error, not a reproduction. With --runxfail, the tests pass once
proposed.patch is applied. The file names keep these files out of the normal test run.
"""

import sys
import threading
import time

import pytest

import discord
from discord.voice_state import ConnectionFlowState

from harness import HANG, PATIENCE, PCM_FRAME, Rig, Source, WatchedLock, child, until


def bug(name):
    return pytest.mark.xfail(strict=True, raises=AssertionError, reason=name)


def setup(ok, what='setup did not happen'):
    if not ok:
        raise RuntimeError(what)


@pytest.fixture
def rig():
    rig = Rig()
    yield rig
    rig.close()


@bug('PlayWhilePaused')
def test_play_while_paused_does_not_strand_the_paused_player(rig):
    first, second = Source(), Source()
    old = rig.play(first, 'first')
    setup(until(lambda: rig.sent))
    rig.vc.pause()
    try:
        rig.play(second, 'second')
    except discord.ClientException:
        return
    ended = until(lambda: ('first', None) in rig.ended, HANG)
    rig.vc.stop()  # The only way to reach any player now.
    assert ended or until(lambda: not old.is_alive(), HANG), 'the paused player waits forever: no after, no cleanup'


@bug('UnlockedSlot')
def test_stop_does_not_forget_the_song_that_after_started(rig):
    following = Source()
    rig.vc.play(Source(), after=lambda _: rig.vc.play(following))
    old = rig.vc._player
    setup(until(lambda: rig.sent))
    real = old.stop

    def stop():  # VoiceClient.stop() calls this, and clears _player when it returns.
        real()
        setup(until(lambda: rig.vc._player is not old), 'after never played the next song')

    old.stop = stop
    rig.vc.stop()
    setup(until(lambda: not old.is_alive()))
    running = [t for t in threading.enumerate() if isinstance(t, discord.player.AudioPlayer) and t.source is following]
    setup(running)
    assert rig.vc._player is running[0], 'a song is playing that is_playing() denies and stop() cannot stop'
    assert rig.vc.is_playing()


@bug('UnlockedSlot')
def test_two_plays_at_once_start_one_song(rig):
    gate = threading.Barrier(2)

    def meet():  # play() asks this between checking for a player and storing the new one.
        if not isinstance(threading.current_thread(), discord.player.AudioPlayer):
            gate.wait(PATIENCE)

    results = []

    def play():
        try:
            rig.vc.play(Source(on_is_opus=meet))
        except Exception as exc:
            results.append(type(exc).__name__)
        else:
            results.append('played')

    threads = [threading.Thread(target=play) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(results) == ['ClientException', 'played'], results


class GatedEvent(threading.Event().__class__):
    """AudioPlayer._resumed, able to hold a thread as it enters clear() or is_set()."""

    def __init__(self):
        super().__init__()
        self.gates = {}

    def arm(self, name):
        self.gates[name] = (threading.Event(), threading.Event())
        return self.gates[name]

    def pass_gate(self, name):
        gate = self.gates.pop(name, None)
        if gate:
            gate[0].set()
            gate[1].wait(PATIENCE)

    def is_set(self):
        self.pass_gate(('is_set', isinstance(threading.current_thread(), discord.player.AudioPlayer)))
        return super().is_set()

    def clear(self):
        self.pass_gate('clear')
        super().clear()


@bug('UnlockedPlayer')
def test_pause_during_stop_does_not_hang_the_player(rig):
    rig.vc._player_lock = lock = WatchedLock()
    player = rig.play(Source())
    setup(until(lambda: rig.sent))
    gated = GatedEvent()
    gated.set()
    player._resumed = gated
    # The player has seen that it isn't stopped, and is about to look whether it is paused.
    at_check, check = gated.arm(('is_set', True))
    setup(at_check.wait(PATIENCE))
    at_clear, clear = gated.arm('clear')
    pauser = threading.Thread(target=rig.vc.pause)
    pauser.start()
    setup(at_clear.wait(PATIENCE))
    stopper = threading.Thread(target=rig.vc.stop)
    stopper.start()
    # Without a lock, stop() runs in the middle of pause(). With one, it is now waiting for pause() to finish.
    setup(until(lambda: not stopper.is_alive() or stopper in lock.waited))
    clear.set()
    pauser.join()
    stopper.join()
    check.set()
    assert until(lambda: rig.ended, HANG), 'stop() returned, but the player waits to be resumed, and nobody can'


@bug('UnlockedPlayer')
def test_pause_after_stop_does_not_hang_the_player(rig):
    """VoiceClient.pause() has loaded the player when stop() runs, and calls AudioPlayer.pause() after that."""
    player = rig.play(Source())
    setup(until(lambda: rig.sent))
    gated = GatedEvent()
    gated.set()
    player._resumed = gated
    at_check, check = gated.arm(('is_set', True))
    setup(at_check.wait(PATIENCE))
    rig.vc.stop()
    player.pause()
    check.set()
    assert until(lambda: rig.ended, HANG), 'stop() returned, but the player waits to be resumed, and nobody can'


@bug('UnlockedPlayer')
def test_stop_right_after_play_leaves_speaking_off(rig):
    stopped = threading.Event()
    main = threading.current_thread()
    rig.on_speak = lambda state: threading.current_thread() is main or stopped.wait(PATIENCE)
    rig.play(Source())
    rig.vc.stop()
    stopped.set()
    setup(until(lambda: rig.ended))
    assert rig.speaking == 'none', 'nothing plays, but the bot shows as speaking'


@bug('UnlockedPlayer')
def test_resume_after_the_song_ended_does_not_turn_speaking_on(rig):
    rig.play(Source(frames=1))
    setup(until(lambda: rig.ended))
    rig.vc.resume()
    assert rig.speaking == 'none', 'nothing plays, but the bot shows as speaking'


@bug('UnlockedPlayer')
def test_a_stopped_player_does_not_turn_off_speaking_for_the_next(rig):
    first = Source(frames=5)
    rig.play(first, 'first')
    first.hold_read()
    rig.vc.stop()
    second = rig.play(Source(), 'second')
    setup(rig.is_sending(second))
    first.frames = 0
    first.let_go()
    setup(until(lambda: rig.ended))
    setup(rig.is_sending(second))
    assert rig.speaking == 'voice', 'the second song plays, but the bot shows as not speaking'


@bug('OverlappingSends')
def test_a_stopped_player_does_not_send_into_the_next_song(rig):
    first = Source()
    old = rig.play(first, 'first')
    first.hold_read()
    rig.vc.stop()
    new = rig.play(Source(), 'second')
    setup(rig.is_sending(new))
    mark = len(rig.sent)
    first.let_go()
    setup(until(lambda: rig.ended))
    late = rig.senders()[mark:].count(old)
    assert not late, f'{late} packets of the stopped song were sent in the middle of the next song'


@bug('OverlappingSends')
def test_the_next_song_waits_for_a_frame_that_is_being_sent(rig):
    rig.vc._send_lock = lock = WatchedLock()
    old = rig.play(Source(), 'first')
    setup(until(lambda: rig.sent))
    inside, go, entered = threading.Event(), threading.Event(), []

    def on_send(packet):
        if threading.current_thread() is not old:
            entered.append(packet)
        elif not inside.is_set():
            inside.set()
            go.wait(PATIENCE)

    rig.on_send = on_send
    setup(inside.wait(PATIENCE))
    rig.vc.stop()
    new = rig.play(Source(), 'second')
    setup(until(lambda: entered or new in lock.waited))
    overlapped = bool(entered)
    go.set()
    setup(rig.is_sending(new))
    assert not overlapped, 'two threads were inside send_audio_packet at once'


@bug('OverlappingSends')
def test_two_players_do_not_use_one_nonce(rig):
    """Both build a packet at once: the same sequence number and nonce go out twice."""
    first = Source()
    rig.play(first, 'first')
    first.hold_read()
    rig.vc.stop()
    new = rig.play(Source(), 'second')
    setup(rig.is_sending(new))
    vc, meet = rig.vc, threading.Barrier(2)
    real = vc.checked_add

    def checked_add(attr, value, limit):  # The nonce has been read but not yet incremented.
        if attr == '_incr_nonce':
            try:
                meet.wait(0.3)
            except threading.BrokenBarrierError:
                meet.reset()
        real(attr, value, limit)

    vc.checked_add = checked_add
    first.let_go()
    setup(until(lambda: rig.ended))
    del vc.checked_add
    nonces = [bytes(packet[-4:]) for _, packet in list(rig.sent)]
    assert len(set(nonces)) == len(nonces), 'two packets were encrypted with the same key and nonce'


@bug('SwapUnpauses')
def test_changing_the_source_keeps_the_player_paused(rig):
    player = rig.play(Source())
    setup(until(lambda: rig.sent))
    rig.vc.pause()
    time.sleep(0.2)  # The silence at the start of a pause has been sent.
    rig.vc.source = Source()
    assert rig.vc.is_paused() and not rig.is_sending(player), 'changing the source resumed a paused player'


@bug('LostSwap')
def test_a_source_set_as_the_old_one_ends_is_played(rig):
    first, second = Source(frames=5), Source()
    rig.play(first)
    first.hold_read()
    first.frames = 0
    rig.vc.source = second
    first.let_go()
    until(lambda: second.reads or rig.ended)
    assert second.reads, 'the new source was accepted, and cleaned up without being played'


@bug('LostSwap')
def test_setting_a_source_after_the_end_is_refused(rig):
    rig.play(Source(frames=1))
    setup(until(lambda: rig.ended))
    second = Source()
    try:
        rig.vc.source = second
    except ValueError:
        return
    until(lambda: second.reads or second.cleanups, HANG)
    assert second.reads or second.cleanups, 'the new source was accepted, and is neither played nor cleaned up'


@bug('MixedFormats')
@pytest.mark.parametrize('opus', [True, False])
def test_a_frame_is_sent_in_its_own_format(rig, opus):
    first = Source(opus=opus)
    rig.play(first)
    first.hold_read()
    encoded = []

    class Encoder:
        SAMPLES_PER_FRAME = 960

        def encode(self, data, _):
            encoded.append(len(data))
            return data[:60]

    rig.vc.encoder = Encoder()
    mark = len(rig.sent)
    encoded.clear()
    rig.vc.source = Source(opus=not opus)
    first.let_go()
    setup(until(lambda: len(rig.sent) >= mark + 2))
    if opus:
        assert set(encoded) <= {len(PCM_FRAME)}, f'libopus is told to read 3840 bytes from a {encoded[0]} byte buffer'
    else:
        size = max(len(packet) for _, packet in rig.sent)
        assert size < 1000, f'a raw PCM frame was sent as if it were Opus, {size} bytes'


@bug('NoEncoder')
def test_an_opus_source_can_be_replaced_by_pcm(rig):
    player = rig.play(Source())
    setup(until(lambda: rig.sent))
    rig.vc.source = Source(opus=False)
    until(lambda: rig.ended, HANG)
    assert not rig.ended and rig.is_sending(player), f'playback died: {rig.ended[0][1]!r}'


@bug('ReconnectWait')
def test_playback_goes_on_after_a_reconnect(rig):
    player = rig.play(Source())
    setup(until(lambda: rig.sent))
    rig.lose_connection()
    time.sleep(0.2)  # The player is waiting now.
    # What VoiceConnectionState._reconnect_until_connected does before each further attempt.
    rig.run(rig.state.disconnect(cleanup=False))
    until(lambda: rig.ended, 0.3)
    rig.connect()
    assert rig.is_sending(player), f'trying again to reconnect ended playback: after got {rig.ended}'


@bug('ReconnectWait')
def test_stop_works_while_reconnecting(rig):
    rig.play(Source())
    setup(until(lambda: rig.sent))
    rig.lose_connection()
    time.sleep(0.2)
    setup(not rig.ended)
    rig.vc.stop()
    assert until(lambda: rig.ended, HANG), 'stop() has no effect until the reconnect timeout, 30 s'


@bug('AbortedStillPlaying')
def test_after_can_play_the_next_song_when_waiting_for_a_reconnect_timed_out():
    rig = Rig(timeout=0.3)
    try:
        errors = []

        def after(_):
            rig.connect()
            try:
                rig.vc.play(Source())
            except discord.ClientException as exc:
                errors.append(str(exc))

        rig.vc.play(Source(), after=after)
        old = rig.vc._player
        setup(until(lambda: rig.sent))
        rig.lose_connection()
        setup(until(lambda: not old.is_alive()))
        assert not errors, f'the player is gone, but play() says: {errors[0]}'
    finally:
        rig.close()


@bug('MissedReconnect')
@pytest.mark.parametrize('read', ['first', 'later'])
def test_speaking_is_on_after_a_reconnect_during_a_slow_read(rig, read):
    source = Source()
    source.hold = read == 'first'
    player = rig.play(source)
    if read == 'later':
        setup(until(lambda: len(rig.sent) >= 3) and rig.speaking == 'voice')
    source.hold_read()
    rig.lose_connection()
    rig.connect()
    source.let_go()
    setup(rig.is_sending(player))
    assert rig.speaking == 'voice', 'audio is sent on a connection that was never told we speak'


@bug('StuckRead')
def test_stop_ends_a_player_whose_ffmpeg_stalled(rig):
    source = child(f'sys.stdout.buffer.write(bytes({3840 * 2}));sys.stdout.flush();time.sleep(60)')
    process = source._process
    rig.play(source)
    setup(until(lambda: rig.sent))
    time.sleep(0.2)
    rig.vc.stop()
    ended = until(lambda: rig.ended, HANG)
    alive = process.poll() is None
    process.kill()
    assert ended and not alive, 'the player is stuck in read(): no after callback, and the child process stays'


@bug('PaceRace')
def test_changing_the_source_does_not_freeze_playback(rig):
    """The switch is forced between the bytecodes of `self.loops += 1`, as Python 3.8, 3.9 and free-threaded builds allow.

    Python 3.10 and later with the GIL don't switch threads there.
    """
    at_store, go = threading.Event(), threading.Event()

    # The attribute write is the store half of `+=`: hold it, then let it finish with its stale value.
    class Player(discord.player.AudioPlayer):
        def __setattr__(self, name, value):
            if name == 'loops' and value > 50 and not at_store.is_set():
                at_store.set()
                go.wait(PATIENCE)
            super().__setattr__(name, value)

    player = Player(Source(), rig.vc, after=lambda error: rig.ended.append(error))
    rig.vc._player = player
    player.start()
    setup(at_store.wait(PATIENCE))
    rig.vc.source = Source()
    go.set()
    time.sleep(0.1)
    mark = len(rig.sent)
    time.sleep(0.5)
    sent = len(rig.sent) - mark
    assert sent > 5, f'{sent} packets in half a second: the player sleeps as long as it had already played'


def test_harness_plays_and_stops(rig):
    """Not a bug: the plain path works, so the failures above come from the interleavings."""
    source = Source(opus=False)
    player = rig.play(source)
    assert rig.is_sending(player)
    assert rig.speaking == 'voice'
    rig.vc.pause()
    assert rig.speaking == 'none'
    rig.vc.resume()
    assert rig.is_sending(player)
    rig.vc.stop()
    assert until(lambda: rig.ended == [('song', None)])
    assert until(lambda: source.cleanups == 1)
    assert rig.speaking == 'none'


def test_disconnect_ends_the_player(rig):
    """Not a bug: closing for good stops the player first, then wakes it."""
    rig.play(Source())
    assert until(lambda: rig.sent)
    rig.run(rig.vc.disconnect())
    assert until(lambda: rig.ended, HANG)
    assert rig.state.state is ConnectionFlowState.disconnected
