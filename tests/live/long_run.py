"""Random faults for some minutes, and then a look at what is left."""

from __future__ import annotations

import asyncio
import collections
import contextlib
import gc
import random
import time
import tracemalloc
from typing import Any, Dict, Iterator, List, NamedTuple, Optional, Tuple

import discord
from discord.backoff import ExponentialBackoff
from discord.gateway import DiscordVoiceWebSocket, DiscordWebSocket, KeepAliveHandler
from discord.player import AudioPlayer
from discord.voice_state import SocketReader, VoiceConnectionState
from gateway_scenarios import gateway_of, hears, live
from runner import Failed, Run, Times, scenario
from voice_scenarios import Ear, Tone, join, leave, voice_link

KEPT = (
    discord.Client,
    DiscordWebSocket,
    DiscordVoiceWebSocket,
    KeepAliveHandler,
    VoiceConnectionState,
    SocketReader,
    AudioPlayer,
)


class Step(NamedTuple):
    pause: float  # before it
    fault: str
    bot: str
    seconds: float  # how long it lasts, if it does
    code: int


# How often each fault comes, compared with the others. A new session isn't among them: as long as the library loses its
# voice clients then (voice.new-session fails), every run would soon end there
FAULTS = {
    'cut the gateway': 4,
    'close the gateway': 2,
    'refuse the gateway': 2,
    'stall the gateway': 2,
    'ask to reconnect': 1,
    'delay a message': 2,
    'cut the voice websocket': 3,
    'close the voice websocket': 1,
    'lose voice packets': 2,
    'move the bot': 3,
    'leave and join': 2,
    'pause and resume': 2,
}


def plan(seed: int, minutes: float) -> List[Step]:
    """The same seed and length always give the same faults."""
    dice = random.Random(seed)
    steps: List[Step] = []
    left = minutes * 60
    while left > 0:
        fault = dice.choices(list(FAULTS), list(FAULTS.values()))[0]
        step = Step(
            dice.uniform(1, 10), fault, dice.choice(['bot-a', 'bot-b']), dice.uniform(2, 10), dice.choice([1000, 4000])
        )
        steps.append(step)
        # Looking whether everything works again takes some seconds too
        left -= step.pause + 6 + (step.seconds if fault.startswith(('refuse', 'stall', 'lose')) else 0)
    return steps


class LongRun:
    settings: Tuple[int, float] = (0, 10.0)  # seed and minutes, from the command line

    def __init__(self, run: Run, a: Any, b: Any) -> None:
        self.run = run
        self.bots: Dict[str, Any] = {'bot-a': a, 'bot-b': b}
        self.speaker: Any = None
        self.ear: Optional[Ear] = None

    async def begin(self) -> None:
        self.ear = Ear(self.run, await join(self.run, self.bots['bot-b'], 'voice-1'))
        await self._speak()

    async def _speak(self) -> None:
        self.speaker = await join(self.run, self.bots['bot-a'], 'voice-1')
        self.speaker.play(Tone())

    async def works(self, what: str) -> None:
        """Both bots get messages, and the audio arrives."""
        assert self.ear is not None
        limit = 3 * Times.patience
        for name, bot in self.bots.items():
            await self.run.until(lambda: self.run.proxy.link(name), f'{name} to be logged in {what}', limit)
            await hears(self.run, bot, f'{name} {what}')
        await self.ear.hears(self.speaker, what)

    async def do(self, step: Step) -> None:
        run, name = self.run, step.bot
        if step.fault == 'cut the gateway':
            live(run, name).cut()
        elif step.fault == 'close the gateway':
            await live(run, name).close(step.code)
        elif step.fault == 'ask to reconnect':
            await live(run, name).say({'op': 7, 'd': None})
        elif step.fault == 'refuse the gateway':
            with run.proxy.refuse('reset', gateway_of(name)):
                live(run, name).cut()
                await asyncio.sleep(step.seconds)
        elif step.fault == 'stall the gateway':
            link = live(run, name)
            link.stall()
            await asyncio.sleep(step.seconds)
            link.flow()
        elif step.fault == 'delay a message':
            await self._delay(step)
        elif step.fault == 'cut the voice websocket':
            voice_link(run, name).cut()
        elif step.fault == 'close the voice websocket':
            await voice_link(run, name).close(4015)
        elif step.fault == 'lose voice packets':
            link = voice_link(run, name)
            link.stall_udp()
            await asyncio.sleep(step.seconds)
            link.flow_udp()
        elif step.fault == 'move the bot':
            await self._move()
        elif step.fault == 'leave and join':
            await leave(run, self.bots['bot-a'])
            await self._speak()
        elif step.fault == 'pause and resume':
            self.speaker.pause()
            await asyncio.sleep(step.seconds / 5)
            self.speaker.resume()
        else:
            raise ValueError(step.fault)

    async def _delay(self, step: Step) -> None:
        match = lambda message: message.what == 'MESSAGE_CREATE' and message.bot == step.bot
        with self.run.proxy.hold(match, seconds=step.seconds / 5) as hold:
            for text in ('late', 'on time'):
                await self.run.post('bot-a', 'text-2', text)
            await self.run.soon(hold.done.wait(), 'the late message')

    async def _move(self) -> None:
        """The second bot moves the first one there and back."""
        b = self.bots['bot-b']
        member = b.server.get_member(self.bots['bot-a'].user.id)
        for channel in ('voice-2', 'voice-1'):
            await member.move_to(b.channel(channel))
        await self.run.until(
            lambda: self.speaker.is_connected() and self.speaker.channel.id == self.run.place['voice-1'], 'the moves'
        )

    def forget(self) -> None:
        """Drop what the program itself has kept, so that it doesn't count as growth."""
        assert self.ear is not None
        self.run.proxy.log.clear()
        self.run.logged.clear()
        self.ear.packets.clear()
        for bot in self.bots.values():
            bot.messages.clear()


@contextlib.contextmanager
def short_pauses(longest: float) -> Iterator[List[float]]:
    """The library's pauses between attempts get longer with each outage, up to 1024 s, even if each one was over quickly.
    They start again only after 34 minutes without any. So a run would wait most of the time. Yields what it wanted to wait.
    """
    wanted: List[float] = []
    delay = ExponentialBackoff.delay

    def shorter(self: Any) -> Any:
        wanted.append(delay(self))
        return min(wanted[-1], longest)

    ExponentialBackoff.delay = shorter
    try:
        yield wanted
    finally:
        ExponentialBackoff.delay = delay


def _alive() -> Dict[str, int]:
    gc.collect()
    things = collections.Counter(type(thing).__name__ for thing in gc.get_objects() if isinstance(thing, KEPT))
    return dict(sorted(things.items()))


@scenario(
    'long-run',
    'Random faults for some minutes. Everything works again after each of them, and nothing is left in the end.',
    logins=(1, 1),
    seconds=lambda: LongRun.settings[1] * 60,
)
async def long_run(run: Run) -> None:
    seed, minutes = LongRun.settings
    steps = plan(seed, minutes)
    run.note(f'Seed {seed}, {minutes:g} minutes.')
    tracemalloc.start()
    try:
        end = time.perf_counter() + minutes * 60
        with short_pauses(Times.patience / 2) as pauses:
            await _faults(run, steps, end)
        run.note(f'The longest pause that the library wanted to make before a new attempt: {max(pauses, default=0):.0f} s.')
        run.logged.clear()  # Errors in it hold on to what they went through
        with contextlib.suppress(Failed):
            await run.until(lambda: not _alive(), 'the last threads to end', 10.0)
        left = _alive()
        run.expect(not left, f'no object of the library is left after closing ({left})')
    finally:
        tracemalloc.stop()


async def _faults(run: Run, steps: List[Step], end: float) -> None:
    async with run.bot('bot-a') as a, run.bot('bot-b') as b:
        state = LongRun(run, a, b)
        await state.begin()
        await state.works('at first')
        done: collections.Counter[str] = collections.Counter()
        first = memory = 0.0
        for number, step in enumerate(steps, 1):
            if time.perf_counter() > end:
                break
            await asyncio.sleep(step.pause)
            run.trace.write('fault', number=number, **step._asdict())
            try:
                await state.do(step)
                await state.works(f'after fault {number}')
            except Failed as exc:
                raise Failed(f'fault {number} ({step.fault}, {step.bot}): {exc}') from None
            state.forget()
            done[step.fault] += 1
            gc.collect()
            memory = tracemalloc.get_traced_memory()[0] / 1e6
            run.trace.write('memory', megabytes=round(memory, 2))
            first = first or memory
        count = sum(done.values())
        run.note(f'{count} faults: {", ".join(f"{times} times {fault}" for fault, times in done.most_common())}.')
        run.note(f"Python's memory after the first fault: {first:.1f} MB, after the last one: {memory:.1f} MB.")
        now = _alive()
        run.expect(now.get('DiscordWebSocket') == 2, f'there are two gateway connections in memory ({now})')
        run.expect(now.get('DiscordVoiceWebSocket') == 2, f'there are two voice connections in memory ({now})')
