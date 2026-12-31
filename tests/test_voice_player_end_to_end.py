"""A bot that plays audio in a call: a real websocket and real UDP to the voice server of tests/fakes, and a real child process.

Besides Discord, libopus is fake, and ffmpeg, for which a Python program stands in.
"""

import asyncio
import contextlib
import shlex
import sys

import pytest

import discord
from discord import opus

from audio_rig import HANG, PATIENCE, Encoder, waits
from fakes import clock
from fakes.voice import Call


async def until(condition, timeout=PATIENCE):
    """Whether `condition` became true in time."""
    with contextlib.suppress(asyncio.TimeoutError):
        await asyncio.wait_for(clock.until(condition), timeout)
    return condition()


class Server(Call):
    """Loses audio that arrives before the bot says whether it is speaking, where Call counts a mistake of the bot.

    The bot says so first, but over TCP. Audio goes over UDP, and can overtake it after a reconnect.
    """

    def datagram_received(self, data, addr):
        if self.rules.speaking or data[:1] == b'\0':  # IP discovery
            super().datagram_received(data, addr)


class Bot:
    """A bot that has joined a call. Use it with `async with`."""

    def __init__(self):
        self.call = Server(legacy=True, peer_version=0)
        self.ended = []  # What the after callbacks got

    async def __aenter__(self):
        await self.call.__aenter__()
        try:
            await self.call.join(timeout=PATIENCE)
        except BaseException:
            await self.call.__aexit__(*sys.exc_info())
            raise
        self.voice = self.call.bot
        return self

    async def __aexit__(self, *error):
        try:
            await self.voice.disconnect(force=True)
        finally:
            await self.call.__aexit__(*error)

    def play(self, source, then=None):
        def after(error):  # On the thread of the player, as bots do it
            self.ended.append(error)
            if then is not None:
                self.play(then)

        self.voice.play(source, after=after)

    async def is_heard(self, value, frames=5):
        """Whether frames that begin with this byte arrive from now on."""
        audio = self.call.rules.audio
        mark = len(audio)
        return await until(lambda: [frame[0] for frame in audio[mark:]].count(value) >= frames, HANG)

    def waits_for_connection(self):
        """Whether the player is waiting for the connection."""
        return waits(self.voice._player_lock) or waits(self.call.state._connected._cond)

    @property
    def speaking(self):
        """What the bot said last about itself in this session."""
        return self.call.rules.speaking[-1:]


@pytest.fixture(autouse=True)
def quick_and_without_libopus(monkeypatch):
    monkeypatch.setattr(opus, 'Encoder', Encoder)
    monkeypatch.setattr('discord.voice_state.ExponentialBackoff.delay', lambda _: 0.01)


def ffmpeg(code):
    code = 'import os,sys,time;out=sys.stdout.buffer;' + code
    return discord.FFmpegPCMAudio('audio.mp3', executable=sys.executable, before_options='-S -c ' + shlex.quote(code))


def endless(value):
    """Audio whose frames consist of this byte."""
    return ffmpeg(f'\nwhile True: out.write(bytes([{value}])*3840)')


# ReconnectWait: the connection is lost during playback, and the first attempt to reconnect fails.


@pytest.mark.asyncio
async def test_a_bot_plays_pauses_reconnects_stops_and_plays_the_next_source():
    async with Bot() as bot:
        first, second, third = endless(1), endless(2), endless(3)
        processes = [source._process for source in (first, second, third)]
        bot.play(first, then=second)
        assert await until(lambda: bot.call.rules.audio)  # The child needs time to start.
        assert await bot.is_heard(1)
        assert bot.speaking == [1]

        bot.voice.pause()
        assert await until(lambda: bot.speaking == [0])
        assert bot.voice.is_paused() and not bot.voice.is_playing()
        bot.voice.resume()
        assert await bot.is_heard(1)
        assert bot.speaking == [1]

        bot.call.refuse.append(503)
        bot.call.gates['open'].clear()
        bot.call.link.end(4006)
        assert await until(lambda: bot.ended or bot.waits_for_connection())
        bot.call.gates['open'].set()  # Only now does the first attempt fail.
        assert await until(lambda: len(bot.call.links) == 2)
        assert not bot.call.refuse
        assert await bot.is_heard(1), f'reconnecting ended playback: after got {bot.ended}'
        assert await until(lambda: bot.speaking == [1])

        bot.voice.stop()
        assert await bot.is_heard(2), 'the source that after plays is not heard'
        assert bot.ended == [None]
        assert await until(lambda: processes[0].poll() is not None)
        assert bot.voice.is_playing()

        bot.voice.stop()
        bot.play(third)
        assert await bot.is_heard(3)
        assert await until(lambda: bot.ended == [None, None])
        assert await until(lambda: bot.speaking == [1])

        await bot.voice.disconnect()
        assert await until(lambda: bot.ended == [None, None, None])
        assert await until(lambda: all(process.poll() is not None for process in processes))
        assert not bot.voice.is_playing()


# StuckRead: ffmpeg stalls.


@pytest.mark.asyncio
async def test_a_bot_goes_on_after_a_stream_that_stalled():
    async with Bot() as bot:
        stalled = ffmpeg('out.write(bytes([1])*3840*5);out.flush();time.sleep(60)')
        process, read, reads = stalled._process, stalled.read, []

        def count():
            reads.append(1)
            return read()

        stalled.read = count
        bot.play(stalled, then=endless(2))
        assert await until(lambda: [frame[0] for frame in bot.call.rules.audio] == [1] * 5)
        assert await until(lambda: len(reads) == 6)  # The player waits for a frame that doesn't come.
        bot.voice.stop()
        heard = await bot.is_heard(2)
        gone = process.poll() is not None
        process.kill()
        assert heard and gone, 'the stalled stream blocks the bot'
        assert bot.ended == [None]


# ExitRace: ffmpeg fails.


@pytest.mark.asyncio
async def test_a_bot_hears_about_a_failure_and_goes_on():
    async with Bot() as bot:
        failing = ffmpeg('out.write(bytes([1])*3840*5);out.flush();os.close(1);time.sleep(1);os._exit(1)')
        bot.play(failing, then=endless(2))
        assert await until(lambda: bot.ended)
        assert await bot.is_heard(2)
        assert isinstance(bot.ended[0], discord.FFmpegProcessError), f'after got {bot.ended[0]!r}'
        nonces = bot.call.rules.nonces
        assert len(set(nonces)) == len(nonces)
