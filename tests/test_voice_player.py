"""Playing, pausing, replacing and stopping audio, with several threads at once. The names are those of specs/audio-player."""

import contextlib
import threading

import pytest

import discord
from discord.player import AudioPlayer
from discord.voice_client import VoiceClient
from discord.voice_state import ConnectionFlowState

from audio_rig import HANG, PATIENCE, Source, WatchedLock, given, rig, until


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
