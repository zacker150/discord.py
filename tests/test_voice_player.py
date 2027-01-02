"""Playing, pausing, replacing and stopping audio, with several threads at once. The names are those of specs/audio-player."""

import asyncio
import contextlib
import gc
import random
import threading
import time
import types

import pytest

import discord
from discord import opus, player as player_module
from discord.enums import SpeakingState
from discord.player import AudioPlayer
from discord.voice_client import VoiceClient
from discord.voice_state import ConnectionFlowState

from audio_rig import HANG, PATIENCE, PCM_FRAME, Encoder, GatedEvent, Source, WatchedLock, given, rig, until
from fakes import clock as fake_clocks
from fakes.voice import READY


def test_audio_plays_pauses_and_stops(rig):
    source = Source(opus=False)
    player = rig.play(source)
    assert rig.is_sending(player)
    assert rig.speaking == 'voice'
    rig.pause()
    assert rig.speaking == 'none'
    rig.vc.resume()
    assert rig.is_sending(player)
    rig.vc.stop()
    assert until(lambda: rig.ended == [('audio', None)])
    assert until(lambda: source.cleanups == 1)
    assert rig.speaking == 'none'


def test_disconnecting_ends_the_player(rig):
    rig.play(Source())
    assert until(lambda: rig.sent)
    rig.run(rig.vc.disconnect())
    assert until(lambda: rig.ended, HANG)
    assert rig.state.state is ConnectionFlowState.disconnected


# UnlockedSlot: play() and stop() on different threads.


def test_stop_does_not_forget_the_audio_that_after_started(rig):
    following = Source()
    rig.vc.play(Source(), after=lambda _: rig.vc.play(following))
    old = rig.vc._player
    given(until(lambda: rig.sent))
    real = old.stop

    def stop():  # VoiceClient.stop() calls this, and clears _player when it returns.
        real()
        given(until(lambda: rig.vc._player is not old), 'after never played the next source')

    old.stop = stop
    rig.vc.stop()
    given(until(lambda: not old.is_alive()))
    running = [t for t in threading.enumerate() if isinstance(t, AudioPlayer) and t.source is following]
    given(running)
    assert rig.vc._player is running[0], 'audio is playing that is_playing() denies and stop() cannot stop'
    assert rig.vc.is_playing()


class PlayerSlot(VoiceClient):
    """Calls hooks when `_player` is loaded or stored."""

    on_load = on_store = staticmethod(lambda value: value)

    @property
    def _player(self):
        return self.on_load(self.__dict__['_player'])

    @_player.setter
    def _player(self, value):
        self.on_store(value)
        self.__dict__['_player'] = value


def test_stop_keeps_the_audio_that_starts_just_as_it_clears_the_player(rig):
    rig.vc._player_lock = lock = WatchedLock()
    in_after, at_store, played = threading.Event(), threading.Event(), threading.Event()

    def after(_):
        in_after.set()
        at_store.wait(PATIENCE)
        rig.vc.play(Source())
        played.set()

    def on_store(value):
        if value is None:  # stop() has found its own player, and is about to clear it.
            in_after.wait(PATIENCE)
            waits = lock.from_now(old)
            at_store.set()
            until(lambda: played.is_set() or waits())

    rig.vc.play(Source(), after=after)
    old = rig.vc._player
    given(until(lambda: rig.sent))
    rig.vc.on_store = on_store
    rig.vc.__class__ = PlayerSlot
    rig.vc.stop()
    given(played.wait(PATIENCE))
    assert rig.vc.is_playing(), 'audio is playing that is_playing() denies and stop() cannot stop'


def test_two_plays_at_once_start_one_source(rig):
    gate = threading.Barrier(2)

    def meet():  # play() asks this between checking for a player and storing the new one.
        if not isinstance(threading.current_thread(), AudioPlayer):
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


@pytest.mark.parametrize('method', ['is_playing', 'is_paused', 'stop', 'pause', 'resume', 'source'])
def test_no_method_fails_when_another_thread_stops_the_player(rig, method):
    rig.play(Source())
    loads = []

    def on_load(player):
        if threading.current_thread() is not main:
            return player
        loads.append(player)
        return player if len(loads) == 1 else None  # Another thread's stop() cleared it after the first load.

    main = threading.current_thread()
    rig.vc.on_load = on_load
    rig.vc.__class__ = PlayerSlot
    try:
        getattr(rig.vc, method) if method == 'source' else getattr(rig.vc, method)()
    except AttributeError as exc:
        pytest.fail(f'{method} failed: {exc}')


def test_stop_reaches_the_audio_that_play_is_just_starting(rig, monkeypatch):
    rig.vc._player_lock = lock = WatchedLock()
    started, go = threading.Event(), threading.Event()
    real = AudioPlayer.start

    def start(self):
        real(self)
        started.set()
        go.wait(PATIENCE)

    monkeypatch.setattr(AudioPlayer, 'start', start)
    starter = threading.Thread(target=rig.play, args=(Source(),))
    starter.start()
    given(started.wait(PATIENCE))
    stopper = threading.Thread(target=rig.vc.stop)
    stopper.start()
    given(until(lambda: not stopper.is_alive() or stopper in lock.waited))
    go.set()
    starter.join()
    stopper.join()
    assert until(lambda: rig.ended, HANG), 'the audio had started when stop() was called, and plays on'


def test_play_fails_cleanly_when_no_thread_can_start(rig, monkeypatch):
    def fail(self):
        raise RuntimeError("can't start new thread")

    with monkeypatch.context() as patch:
        patch.setattr(AudioPlayer, 'start', fail)
        with pytest.raises(RuntimeError):
            rig.vc.play(Source())
    assert not rig.vc.is_playing()
    player = rig.play(Source())
    assert rig.is_sending(player)


# PlayWhilePaused: play() while other audio is paused.


def test_play_while_paused_does_not_strand_the_paused_player(rig):
    first = Source()
    old = rig.play(first, 'first')
    given(until(lambda: rig.sent))
    rig.pause()
    with contextlib.suppress(discord.ClientException):
        rig.play(Source(), 'second')
    rig.vc.stop()  # The only way to reach any player now.
    assert until(lambda: not old.is_alive(), HANG), 'the paused player waits forever: no after, no cleanup'
    assert ('first', None) in rig.ended and first.cleanups


def test_play_while_paused_is_refused(rig):
    player = rig.play(Source())
    given(until(lambda: rig.sent))
    rig.pause()
    with pytest.raises(discord.ClientException, match='Already playing audio'):
        rig.vc.play(Source())
    rig.vc.resume()
    assert rig.is_sending(player)
    rig.pause()
    rig.vc.stop()
    assert rig.is_sending(rig.play(Source(), 'second'))


# UnlockedPlayer: stop(), pause() and resume() at the same moment, or after the end.


def is_player(thread):
    return isinstance(thread, AudioPlayer)


def is_no_player(thread):
    return not isinstance(thread, AudioPlayer)


def test_pause_during_stop_does_not_hang_the_player(rig):
    rig.vc._player_lock = lock = WatchedLock()
    player = rig.play(Source())
    given(until(lambda: rig.sent))
    # The player has seen that it isn't stopped, and is about to look whether it is paused.
    ended = GatedEvent()
    player._end, (at_check, check) = ended, ended.arm('is_set', is_player)
    given(at_check.wait(PATIENCE))
    resumed = GatedEvent(is_set=True)
    player._resumed, (at_clear, clear) = resumed, resumed.arm('clear', is_no_player)
    pauser = threading.Thread(target=rig.vc.pause)
    pauser.start()
    given(at_clear.wait(PATIENCE))
    stopper = threading.Thread(target=rig.vc.stop)
    stopper.start()
    # Without a lock, stop() runs in the middle of pause(). With one, it is now waiting for pause() to finish.
    given(until(lambda: not stopper.is_alive() or stopper in lock.waited))
    clear.set()
    pauser.join()
    stopper.join()
    check.set()
    assert until(lambda: rig.ended, HANG), 'stop() returned, but the player waits to be resumed, and nobody can'


def test_pause_after_stop_does_not_hang_the_player(rig):
    """VoiceClient.pause() has loaded the player when stop() runs, and calls AudioPlayer.pause() after that."""
    player = rig.play(Source())
    given(until(lambda: rig.sent))
    ended = GatedEvent()
    player._end, (at_check, check) = ended, ended.arm('is_set', is_player)
    given(at_check.wait(PATIENCE))
    rig.vc.stop()
    player.pause()
    check.set()
    assert until(lambda: rig.ended, HANG), 'stop() returned, but the player waits to be resumed, and nobody can'


def test_resume_during_stop_leaves_speaking_off(rig):
    rig.vc._player_lock = lock = WatchedLock()
    player = rig.play(Source())
    given(until(lambda: rig.sent))
    rig.pause()
    resumed = GatedEvent()
    old, player._resumed = player._resumed, resumed
    at_set, go = resumed.arm('set', is_no_player)
    resumer = threading.Thread(target=rig.vc.resume)
    resumer.start()
    given(at_set.wait(PATIENCE))
    stopper = threading.Thread(target=rig.vc.stop)
    stopper.start()
    # Without a lock, stop() runs in the middle of resume(). With one, it is now waiting for resume() to finish.
    given(until(lambda: not stopper.is_alive() or stopper in lock.waited))
    go.set()
    resumer.join()
    stopper.join()
    old.set()  # The player waits for the event that it had when it was paused.
    given(until(lambda: rig.ended))
    assert rig.speaking == 'none', 'nothing plays, but the bot shows as speaking'


def test_stop_while_the_player_announces_leaves_speaking_off(rig):
    rig.vc._player_lock = lock = WatchedLock()
    announcing, stopped = threading.Event(), threading.Event()
    main = threading.current_thread()

    def on_speak(state):  # The player has seen that it is playing, and is telling Discord so.
        if threading.current_thread() is not main and not announcing.is_set():
            announcing.set()
            # Without a lock, stop() runs now, and "speaking" arrives after it. With one, stop() waits for this call.
            until(lambda: stopped.is_set() or main in lock.waited)

    rig.on_speak = on_speak
    rig.play(Source())
    given(announcing.wait(PATIENCE))
    rig.vc.stop()
    stopped.set()
    given(until(lambda: rig.ended))
    assert rig.speaking == 'none', 'nothing plays, but the bot shows as speaking'


def test_resume_after_the_end_does_not_turn_speaking_on(rig):
    rig.play(Source(frames=1))
    given(until(lambda: rig.ended))
    rig.vc.resume()
    assert rig.speaking == 'none', 'nothing plays, but the bot shows as speaking'


def test_a_stopped_player_does_not_turn_off_speaking_for_the_next(rig):
    first = Source(frames=5)
    rig.play(first, 'first')
    first.hold_read()
    rig.vc.stop()
    second = rig.play(Source(), 'second')
    given(rig.is_sending(second))
    first.frames = 0
    first.let_go()
    given(until(lambda: rig.ended))
    given(rig.is_sending(second))
    assert rig.speaking == 'voice', 'the second source plays, but the bot shows as not speaking'


def is_free(rig, name):
    """Whether another thread can take this lock of the voice client now."""
    lock, result = getattr(rig.vc, name, threading.Lock()), []

    def take():
        result.append(lock.acquire(timeout=0.5))
        if result[0]:
            lock.release()

    thread = threading.Thread(target=take)
    thread.start()
    thread.join()
    return result[0]


def test_a_replaced_source_is_cleaned_up_without_our_lock(rig):
    free = []

    class Last(Source):
        def cleanup(self):
            free.append(is_free(rig, '_player_lock'))

    rig.play(Last())
    for count in range(1, 6):
        rig.vc.source = Last()
        assert until(lambda: gc.collect() or len(free) >= count)
    assert all(free)


# ReconnectWait: the connection is lost during playback.


def test_playback_goes_on_after_a_second_attempt_to_reconnect(rig):
    player = rig.play(Source())
    given(until(lambda: rig.sent))
    rig.lose_connection()
    given(until(rig.waits_for_connection))
    rig.refuse_connection()
    given(until(lambda: rig.ended or rig.waits_for_connection()))
    rig.connect()
    assert rig.is_sending(player), f'trying again to reconnect ended playback: after got {rig.ended}'


def test_stop_works_while_reconnecting(rig):
    rig.play(Source())
    given(until(lambda: rig.sent))
    rig.lose_connection()
    given(until(rig.waits_for_connection))
    rig.vc.stop()
    assert until(lambda: rig.ended, HANG), 'stop() has no effect until the reconnect timeout, 30 s'


def test_playback_survives_a_connection_that_is_gone_before_the_player_wakes(rig):
    player = rig.play(Source())
    given(until(lambda: rig.sent))
    rig.lose_connection()
    given(until(rig.waits_for_connection))
    real, answers = rig.vc.is_connected, []

    def is_connected():
        connected = real()
        if threading.current_thread() is player:
            answers.append(connected)
        return connected

    async def up_and_down():
        with getattr(rig.vc, '_player_lock', contextlib.nullcontext()):  # So the player can't run in between.
            before, rig.state.state = rig.state.state, ConnectionFlowState.connected
            rig.state.state = before

    rig.vc.is_connected = is_connected
    rig.run(up_and_down())
    given(until(lambda: rig.ended or answers))
    given(until(lambda: rig.ended or rig.waits_for_connection()))
    rig.connect()
    assert rig.is_sending(player), f'playback ended although the bot is still reconnecting: {rig.ended}'


def test_playback_survives_a_connection_that_is_lost_again_at_once(rig):
    player = rig.play(Source())
    given(until(lambda: rig.sent))
    rig.lose_connection()
    given(until(rig.waits_for_connection))
    real, armed = rig.vc.is_connected, [True]

    def is_connected():
        connected = real()
        if connected and armed and threading.current_thread() is player:
            armed.clear()
            rig.lose_connection()  # Right after the player saw the connection come up.
        return connected

    rig.vc.is_connected = is_connected
    rig.connect()
    given(until(lambda: not armed))
    given(until(lambda: rig.ended or rig.waits_for_connection()))
    rig.connect()
    assert rig.is_sending(player), f'playback ended although the bot is still reconnecting: {rig.ended}'


def test_playback_survives_a_connection_that_is_lost_just_before_a_frame(rig):
    """send_audio_packet() raises then, which is for other callers."""
    player = rig.play(Source())
    given(until(lambda: rig.sent))
    real, armed = rig.vc.is_connected, [True]

    def is_connected():
        connected = real()
        if connected and armed and threading.current_thread() is player:
            armed.clear()
            rig.lose_connection()  # Right after the player saw that it is connected.
        return connected

    rig.vc.is_connected = is_connected
    given(until(lambda: not armed))
    given(until(lambda: rig.ended or rig.waits_for_connection()))
    rig.connect()
    assert rig.is_sending(player), f'playback ended although the bot is reconnecting: {rig.ended}'
    rig.vc.stop()
    assert until(lambda: rig.ended, HANG)
    assert rig.ended == [('audio', None)], 'the dropped frame is no error'


def test_an_error_of_an_overridden_send_ends_the_audio(rig):
    """Also one of the class that send_audio_packet() raises while not connected."""
    error = discord.ClientException('mine')

    class Client(VoiceClient):
        def send_audio_packet(self, data, *, encode=True):
            raise error

    rig.vc.__class__ = Client
    rig.play(Source())
    assert until(lambda: rig.ended, HANG), 'the player goes on without sending anything'
    assert rig.ended == [('audio', error)]


# AbortedStillPlaying: the connection doesn't come back.


def test_after_can_play_the_next_source_when_the_reconnect_timed_out(rig):
    rig.state.timeout = 0.1
    errors = []

    def after(_):
        rig.state.timeout = PATIENCE  # The library reconnects with this timeout too.
        rig.connect()
        try:
            rig.vc.play(Source())
        except discord.ClientException as exc:
            errors.append(str(exc))

    rig.vc.play(Source(), after=after)
    old = rig.vc._player
    given(until(lambda: rig.sent))
    rig.lose_connection()
    given(until(lambda: not old.is_alive()))
    assert not errors, f'the player is gone, but play() says: {errors[0]}'
    assert rig.is_sending(rig.vc._player)


# StuckRead: stop() during a read() that doesn't return. test_voice_ffmpeg.py has the tests with a child process.


def test_stop_reaches_a_source_that_is_replaced_as_its_read_begins(rig):
    """The player has loaded the source, and has yet to note it as the one that stop() must interrupt."""
    rig.vc._player_lock = lock = WatchedLock()
    loaded, go = threading.Event(), threading.Event()

    class Stalling(Source):
        def _interrupt(self):
            self.release.set()

    class Player(AudioPlayer):
        @property
        def source(self):
            source = self.__dict__['source']
            if threading.current_thread() is self and not loaded.is_set():
                loaded.set()
                go.wait(PATIENCE)
            return source

        @source.setter
        def source(self, value):
            self.__dict__['source'] = value

    first = Stalling()
    first.hold = True
    player = Player(first, rig.vc, after=lambda error: rig.ended.append(error))
    rig.vc._player = player
    player.start()
    given(loaded.wait(PATIENCE))

    def replace_and_stop():
        rig.vc.source = Source()
        rig.vc.stop()

    other = threading.Thread(target=replace_and_stop)
    other.start()
    given(until(lambda: not other.is_alive() or other in lock.waited))
    go.set()
    other.join()
    ended = until(lambda: rig.ended, HANG)
    first.let_go()
    assert ended, 'stop() interrupted the new source, and the player is stuck in the old one'


def test_a_source_replaced_during_a_pause_is_cleaned_up_at_once(rig):
    cleaned = threading.Event()

    class Last(Source):
        def cleanup(self):
            cleaned.set()

    rig.play(Last())
    given(until(lambda: rig.sent))
    rig.pause()
    rig.vc.source = Source()
    gc.collect()
    assert cleaned.wait(HANG)


# OverlappingSends: a stopped player that is still busy when the next one starts.


def test_a_stopped_player_does_not_send_into_the_next_audio(rig):
    first = Source()
    old = rig.play(first, 'first')
    first.hold_read()
    rig.vc.stop()
    new = rig.play(Source(), 'second')
    given(rig.is_sending(new))
    mark = len(rig.sent)
    first.let_go()
    given(until(lambda: rig.ended))
    late = rig.senders()[mark:].count(old)
    assert not late, f'{late} packets of the stopped audio were sent in the middle of the next'


@pytest.mark.parametrize('sending', ['frame', 'silence'])
def test_the_next_audio_waits_for_a_packet_that_is_being_sent(rig, sending):
    rig.vc._send_lock = lock = WatchedLock()
    first = Source()
    old = rig.play(first, 'first')
    given(until(lambda: rig.sent))
    inside, go, entered = threading.Event(), threading.Event(), []

    def on_send(packet):
        if threading.current_thread() is not old:
            entered.append(packet)
        elif not inside.is_set():
            inside.set()
            go.wait(PATIENCE)

    if sending == 'silence':  # The first packet of a player that is stopped during read() is silence.
        first.hold_read()
        rig.vc.stop()
        rig.on_send = on_send
        first.let_go()
        given(inside.wait(PATIENCE))
    else:
        rig.on_send = on_send
        given(inside.wait(PATIENCE))
        rig.vc.stop()
    new = rig.play(Source(), 'second')
    given(until(lambda: entered or new in lock.waited))
    overlapped = bool(entered)
    go.set()
    given(rig.is_sending(new))
    assert not overlapped, 'two threads were inside send_audio_packet at once'


def test_two_players_do_not_use_one_nonce(rig):
    """Both build a packet at once: the same sequence number and nonce go out twice."""
    rig.vc._send_lock = lock = WatchedLock()
    old = rig.play(Source(), 'first')
    given(until(lambda: rig.sent))
    real, inside, other_sent = rig.vc.checked_add, threading.Event(), threading.Event()

    def checked_add(attr, value, limit):
        if attr == '_incr_nonce':  # The nonce has been read but not yet incremented.
            if threading.current_thread() is not old:
                other_sent.set()
            elif not inside.is_set():
                inside.set()
                until(lambda: other_sent.is_set() or lock.waited)
        real(attr, value, limit)

    rig.vc.checked_add = checked_add
    given(inside.wait(PATIENCE))
    rig.vc.stop()
    new = rig.play(Source(), 'second')
    given(rig.is_sending(new))
    given(until(lambda: rig.ended))
    nonces = [bytes(packet[-4:]) for _, packet in list(rig.sent)]
    assert len(set(nonces)) == len(nonces), 'two packets were encrypted with the same key and nonce'


@pytest.mark.filterwarnings('ignore::pytest.PytestUnhandledThreadExceptionWarning')
@pytest.mark.parametrize('method', ['read', 'is_opus', 'cleanup', 'after'])
def test_user_code_runs_without_our_locks_and_may_raise(rig, method):
    held = []

    def check():
        if isinstance(threading.current_thread(), AudioPlayer):
            held.append(not (is_free(rig, '_player_lock') and is_free(rig, '_send_lock')))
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
    assert rig.is_sending(rig.play(Source(), 'next'))  # Nothing is left locked.
    vars(source).pop(method, None)  # It is garbage from here on. A player of a later test may be the one that collects it.


def test_a_client_subclass_may_stop_while_sending(rig):
    class Client(VoiceClient):
        def send_audio_packet(self, data, *, encode=True):
            super().send_audio_packet(data, encode=encode)
            if len(rig.sent) == 3:
                self.stop()

    rig.vc.__class__ = Client
    rig.play(Source())
    assert until(lambda: rig.ended == [('audio', None)], HANG)


def test_a_client_subclass_can_count_the_audio_that_was_sent(rig):
    audio_results, silence_results = [], []

    class Client(VoiceClient):
        def send_audio_packet(self, data, *, encode=True):
            sent = super().send_audio_packet(data, encode=encode)
            if not encode and data == opus.OPUS_SILENCE:
                silence_results.append(sent)
            else:
                audio_results.append(sent)
            return sent

    def on_send(_packet):
        if len(audio_results) == 3:
            raise BlockingIOError

    rig.vc.__class__ = Client
    rig.on_send = on_send
    rig.play(Source(frames=10))
    assert until(lambda: rig.ended == [('audio', None)], HANG)
    assert audio_results == [True] * 3 + [False] + [True] * 6
    assert silence_results == [True] * 5


# LostSwap: the source is replaced just as the old one ends, or later.


def test_a_source_set_as_the_old_one_ends_is_played(rig):
    first, second = Source(frames=5), Source()
    rig.play(first)
    first.hold_read()
    first.frames = 0
    rig.vc.source = second
    first.let_go()
    given(until(lambda: second.reads or rig.ended))
    assert second.reads, 'the new source was accepted, and cleaned up without being played'


@pytest.mark.parametrize('through', ['client', 'player'])
def test_a_source_set_while_the_player_ends_is_played_or_refused(rig, through):
    """The setter has seen that the player isn't stopped, and is about to store the new source."""
    rig.vc._player_lock = lock = WatchedLock()
    first, second = Source(frames=5), Source()
    player = rig.play(first)
    first.hold_read()
    first.frames = 0
    ended, refused = GatedEvent(), []
    player._end, (at_check, check) = ended, ended.arm('is_set', lambda thread: thread is setter)

    def replace():
        try:
            if through == 'client':
                rig.vc.source = second
            else:
                player.set_source(second)
        except ValueError as exc:
            refused.append(exc)

    setter = threading.Thread(target=replace)
    setter.start()
    given(until(lambda: at_check.is_set() or not setter.is_alive()))
    waits = lock.from_now(player)
    first.let_go()
    # Without a lock, the player ends now. With one, it waits for the setter, and then sees the new source.
    given(until(lambda: rig.ended or second.reads or waits()))
    check.set()
    setter.join()
    given(until(lambda: rig.ended or second.reads))
    assert second.reads or refused, 'the new source was accepted, and is not played'


def test_setting_a_source_after_the_end_is_refused(rig):
    rig.play(Source(frames=1))
    given(until(lambda: rig.ended))
    given(rig.vc.source is not None)
    with pytest.raises(ValueError, match='Not playing anything'):
        rig.vc.source = Source()
    with pytest.raises(ValueError, match='Not playing anything'):
        rig.vc._player.set_source(Source())


@pytest.mark.parametrize('where', ['player thread', 'loop'])
@pytest.mark.parametrize('what', ['play', 'stop', 'pause', 'resume', 'source', 'disconnect'])
def test_after_may_call_anything(rig, what, where):
    done = []

    async def on_loop():
        if what == 'disconnect':
            await rig.vc.disconnect()
        else:
            call()

    def call():
        if what == 'play':
            rig.vc.play(Source())
        elif what == 'source':
            with pytest.raises(ValueError):
                rig.vc.source = Source()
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
    assert until(lambda: done, HANG) and until(lambda: not old.is_alive(), HANG)
    assert done == [None] and first.cleanups
    assert rig.vc.is_playing() == (what == 'play')
    if what == 'play':
        assert rig.is_sending(rig.vc._player)


# MixedFormats: PCM is replaced by Opus audio, or the other way round, during read().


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
    rig.vc.source = Source(opus=not opus)
    first.let_go()
    given(until(lambda: len(rig.sent) >= mark + 2))
    if opus:
        assert set(encoded) <= {len(PCM_FRAME)}, f'libopus is told to read 3840 bytes from a {encoded[0]} byte buffer'
    else:
        size = max(len(packet) for _, packet in list(rig.sent))
        assert size < 1000, f'a raw PCM frame was sent as if it were Opus, {size} bytes'


# NoEncoder: the first PCM audio of a voice client comes in through the source setter.


def test_setting_a_source_does_not_replace_the_encoder_of_the_next_audio(rig, monkeypatch):
    """The setter is making its encoder while another thread stops the audio and plays the next."""
    rig.vc._player_lock = lock = WatchedLock()
    making, go = threading.Event(), threading.Event()

    class SlowEncoder(Encoder):
        def __init__(self, **settings):
            self.settings = settings
            if threading.current_thread() is setter:
                making.set()
                go.wait(PATIENCE)

    def replace():
        with contextlib.suppress(ValueError):  # not playing anything
            rig.vc.source = Source(opus=False)

    def play_next():
        rig.vc.stop()
        rig.vc.play(Source(opus=False), bitrate=64)

    monkeypatch.setattr(opus, 'Encoder', SlowEncoder)
    rig.play(Source())
    given(until(lambda: rig.sent))
    setter, other = threading.Thread(target=replace), threading.Thread(target=play_next)
    setter.start()
    given(making.wait(PATIENCE))
    waits = lock.from_now(other)
    other.start()
    given(until(lambda: waits() or not other.is_alive()))
    go.set()
    setter.join()
    other.join()
    assert rig.vc.encoder.settings.get('bitrate') == 64, 'the next audio lost the encoder settings given to play()'


def test_a_refused_pcm_source_makes_no_encoder(rig):
    rig.play(Source(frames=1))
    given(until(lambda: rig.ended))
    with pytest.raises(ValueError):
        rig.vc.source = Source(opus=False)
    assert rig.vc.encoder is discord.utils.MISSING


def test_an_opus_source_can_be_replaced_by_pcm(rig):
    player = rig.play(Source())
    given(until(lambda: rig.sent))
    second = Source(opus=False)
    rig.vc.source = second
    given(until(lambda: rig.ended or second.reads > 1))
    assert not rig.ended, f'playback died: {rig.ended[0][1]!r}'
    assert rig.is_sending(player)


# SwapUnpauses: the source is replaced during a pause.


class Clock:
    """Stands in for the time module in discord/player.py. sleep() moves it on, and notes for how long."""

    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def perf_counter(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds
        time.sleep(0.0005)


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(player_module, 'time', types.SimpleNamespace(perf_counter=clock.perf_counter, sleep=clock.sleep))
    return clock


def test_a_new_source_does_not_catch_up_what_the_old_one_lost(rig, clock):
    """The old source stalls for a minute, and is replaced during that read()."""
    first = Source()
    rig.play(first)
    given(until(lambda: len(clock.sleeps) > 10))
    first.hold_read()
    clock.now += 60
    rig.vc.source = Source()
    mark = len(clock.sleeps)
    first.let_go()
    given(until(lambda: len(clock.sleeps) >= mark + 40))
    burst = sum(seconds == 0 for seconds in clock.sleeps[mark : mark + 40])
    assert not burst, f'{burst} of 40 packets were sent without a gap after the source was replaced'


def test_changing_the_source_keeps_the_player_paused(rig):
    rig.play(Source())
    given(until(lambda: rig.sent))
    rig.pause()
    second = Source()
    rig.vc.source = second
    assert rig.vc.is_paused(), 'changing the source resumed a paused player'
    assert not second.reads
    rig.vc.resume()
    assert until(lambda: second.reads)


# MissedReconnect: the connection is lost and restored while the player is inside read().


@pytest.mark.parametrize('read', ['first', 'later'])
def test_speaking_is_on_after_a_reconnect_during_a_slow_read(rig, read):
    source = Source()
    source.hold = read == 'first'
    player = rig.play(source)
    if read == 'later':
        given(until(lambda: len(rig.sent) >= 3) and rig.speaking == 'voice')
    source.hold_read()
    rig.lose_connection()
    rig.connect()
    source.let_go()
    given(rig.is_sending(player))
    assert rig.speaking == 'voice', 'audio is sent on a connection that was never told we speak'


@pytest.mark.parametrize('before', ['a frame', 'the first frame after another reconnect'])
def test_speaking_is_on_after_a_reconnect_that_begins_just_before(rig, before):
    """A new websocket is there before its handshake, which ends by saying that the bot isn't speaking."""
    player = rig.play(Source())
    given(until(lambda: rig.sent) and rig.speaking == 'voice')
    if before != 'a frame':
        rig.lose_connection()
        given(until(rig.waits_for_connection))
    real, armed = rig.vc.is_connected, [True]
    ready = rig.call.gates[READY]

    async def open_the_next():
        old = rig.vc.ws
        rig.gate.set()
        await fake_clocks.until(lambda: rig.vc.ws is not old)

    def is_connected():
        connected = real()
        if connected and armed and threading.current_thread() is player:
            armed.clear()
            # All of this right after the player saw that it is connected.
            rig.loop.call_soon_threadsafe(ready.clear)
            rig.lose_connection()
            rig.run(open_the_next())
        return connected

    rig.vc.is_connected = is_connected
    if before != 'a frame':
        rig.connect()
    given(until(lambda: not armed))
    given(until(rig.waits_for_connection))
    rig.loop.call_soon_threadsafe(ready.set)
    assert rig.is_sending(player)
    assert rig.speaking == 'voice', 'audio is sent, but the bot shows as not speaking'


@pytest.mark.parametrize('call', ['pause', 'stop'])
def test_a_player_paused_or_stopped_during_its_first_read_does_not_announce_speaking(rig, call):
    source = Source()
    source.hold = True
    player = rig.play(source)
    source.hold_read()
    getattr(rig.vc, call)()
    source.let_go()
    given(until(lambda: rig.ended if call == 'stop' else player._resumed._cond._waiters))
    assert rig.speaking == 'none', f'nothing plays after {call}(), but the bot shows as speaking'


# PaceRace: the pace of the player after a pause or an outage.


def test_resuming_does_not_freeze_playback(rig, clock):
    """The switch is forced between the bytecodes of `self.loops += 1`, as Python 3.8, 3.9 and free-threaded builds allow.

    Python 3.10 and later with the GIL don't switch threads there.
    """
    at_store, go = threading.Event(), threading.Event()

    # The attribute write is the store half of `+=`: hold it, then let it finish with its stale value.
    class Player(AudioPlayer):
        def __setattr__(self, name, value):
            if name == 'loops' and value > 500 and not at_store.is_set():
                at_store.set()
                go.wait(PATIENCE)
            super().__setattr__(name, value)

    player = Player(Source(), rig.vc, after=lambda error: rig.ended.append(error))
    rig.vc._player = player
    player.start()
    given(at_store.wait(PATIENCE))
    rig.vc.pause()
    rig.vc.resume()
    mark = len(clock.sleeps)
    go.set()
    given(until(lambda: len(clock.sleeps) >= mark + 5))
    longest = max(clock.sleeps[mark:])
    assert longest < 1, f'the player sleeps for {longest:.0f} s, as long as it had already played'


@pytest.mark.parametrize('what', ['pause', 'outage'])
def test_lost_time_is_not_caught_up_by_a_burst(rig, clock, what):
    rig.play(Source())
    given(until(lambda: len(clock.sleeps) > 10))
    if what == 'pause':
        rig.pause()
    else:
        rig.lose_connection()
        given(until(rig.waits_for_connection))
    clock.now += 60
    mark = len(clock.sleeps)
    rig.vc.resume() if what == 'pause' else rig.connect()
    given(until(lambda: len(clock.sleeps) >= mark + 40))
    burst = sum(seconds == 0 for seconds in clock.sleeps[mark : mark + 40])
    assert not burst, f'{burst} of 40 packets were sent without a gap after the {what}'


def test_a_pause_during_a_slow_read_is_not_caught_up_by_a_burst(rig, clock):
    """The player is inside read() all the time, so it doesn't see that it was paused."""
    first = Source()
    rig.play(first)
    given(until(lambda: len(clock.sleeps) > 10))
    first.hold_read()
    clock.now += 60
    rig.vc.pause()
    rig.vc.resume()
    mark = len(clock.sleeps)
    first.let_go()
    given(until(lambda: len(clock.sleeps) >= mark + 40))
    burst = sum(seconds == 0 for seconds in clock.sleeps[mark : mark + 40])
    assert not burst, f'{burst} of 40 packets were sent without a gap after the pause'


def test_resuming_during_a_reconnect_announces_the_new_ssrc(rig):
    """resume() says so with the SSRC of the last connection, as READY hasn't come. Discord plays audio with the last one."""
    player = rig.play(Source())
    given(until(lambda: rig.sent))
    rig.pause()
    rig.lose_connection()
    ws, old = rig.state.ws, rig.state.ssrc
    rig.call.gates[READY].clear()  # The server doesn't answer IDENTIFY.
    rig.loop.call_soon_threadsafe(rig.gate.set)
    given(until(lambda: rig.state.ws is not ws))
    rig.vc.resume()
    rules = rig.call.rules
    given(until(lambda: rules.announced == [old] and rules.speaking == [SpeakingState.voice.value]))
    rig.loop.call_soon_threadsafe(rig.call.gates[READY].set)
    heard = len(rules.audio)
    assert rig.is_sending(player)
    assert until(lambda: len(rules.audio) >= heard + 3), 'Discord plays nothing'
    assert rules.announced[-1] == rules.ssrc != old
    assert rig.speaking == 'voice'


# All of it together.


def test_random_calls_from_three_threads_during_outages(rig):
    everything, failures = [], []
    allowed = (discord.ClientException, ValueError)  # already playing, not connected, not playing anything

    def make():
        return Source(frames=random.choice([0, 1, 3, 10, 1000]), opus=random.random() < 0.5)

    def play(depth=0):
        source, afters = make(), []

        def after(error):
            afters.append(error)
            if error is not None:
                failures.append(error)
            if depth < 3 and random.random() < 0.5:
                attempt(lambda: play(depth + 1))

        rig.vc.play(source, after=after)
        everything.append(afters)

    def swap():
        rig.vc.source = make()

    def attempt(call):
        try:
            call()
        except allowed:
            pass
        except Exception as exc:
            failures.append(exc)

    def user(deadline):
        while time.monotonic() < deadline:
            attempt(random.choice([play, play, swap, rig.vc.stop, rig.vc.pause, rig.vc.resume]))
            time.sleep(random.random() / 100)

    def players():
        rig.vc.stop()  # Again and again, because `after` may have played one more source. It must reach them all.
        return [t for t in threading.enumerate() if isinstance(t, AudioPlayer)]

    # Several short rounds, because each end can go wrong in another way.
    for _ in range(6):
        deadline = time.monotonic() + 0.5
        threads = [threading.Thread(target=user, args=(deadline,)) for _ in range(3)]
        for thread in threads:
            thread.start()
        while time.monotonic() < deadline:
            rig.lose_connection()
            time.sleep(random.random() / 20)
            rig.connect()
            time.sleep(random.random() / 5)
        for thread in threads:
            thread.join()
        assert until(lambda: not players(), HANG), f'{len(players())} players are left behind'
        assert rig.speaking == 'none', 'nothing plays, but the bot shows as speaking'

    assert not failures, failures[:3]
    assert everything and all(len(afters) == 1 for afters in everything)
    nonces = [bytes(packet[-4:]) for _, packet in rig.sent]
    assert len(set(nonces)) == len(nonces)
