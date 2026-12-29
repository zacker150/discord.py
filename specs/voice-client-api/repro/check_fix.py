"""Tries to break ../proposed.patch, on the real library with a fake Discord. Every test passes with the patch.

Run it in a copy of the repository with the patch applied:

    python -m pytest -q <this folder>/check_fix.py -p no:cacheprovider
"""

import asyncio
import gc
import logging
import os
import random
import sys
import threading
import weakref

import pytest

sys.path.insert(0, os.path.dirname(__file__))

from discord import ClientException, VoiceClient, VoiceProtocol  # noqa: E402
from discord.voice_state import SocketReader  # noqa: E402
from fake_discord import A, B, outcome, quiet, running, until  # noqa: E402

pytestmark = pytest.mark.asyncio


# Readers that were told to stop. The library's socket reader never ends if that happens while its thread still starts,
# which is `StartupReset` in ../../socket-reader. So these tests check that a client stops its reader, not that it ends.
stopped = weakref.WeakSet()


@pytest.fixture(autouse=True)
def notice_stops(monkeypatch):
    original = SocketReader.stop

    def stop(self):
        stopped.add(self)
        original(self)

    monkeypatch.setattr(SocketReader, 'stop', stop)


def readers():
    """Socket readers that nobody has stopped."""
    threads = threading.enumerate()
    return [thread for thread in threads if isinstance(thread, SocketReader) and thread not in stopped]


def voice_tasks():
    names = ('Voice connector', 'Voice websocket poller')
    return [task for task in asyncio.all_tasks() if task.get_name() in names]


async def nothing_left(discord):
    await quiet(discord)
    await until(lambda: not readers() and not voice_tasks())
    assert discord.registered is None
    assert discord.place is None
    assert all(socket.closed.done() for socket in discord.sockets)


def cancelled(error):
    return isinstance(error, asyncio.CancelledError)


async def turns(count):
    for _ in range(count):
        await asyncio.sleep(0)


# Cancellation in every turn of the event loop. `twice` cancels again a few turns later.


@pytest.mark.parametrize('twice', [None, 0, 1, 2, 3, 5])
async def test_cancel_connect_anywhere(twice):
    finished = 0
    for count in range(60):
        async with running(latency=0) as discord:
            joining = asyncio.ensure_future(discord.a.connect(timeout=5))
            await turns(count)
            joining.cancel()
            if twice is not None:
                await turns(twice)
                joining.cancel()
            error = await outcome(joining)
            if error is None:
                finished += 1
                assert discord.served(discord.registered)
                await discord.registered.disconnect()
            else:
                assert cancelled(error)
            await nothing_left(discord)
            # The bot can join again at once.
            await discord.a.connect(timeout=5)
    assert 0 < finished < 60


@pytest.mark.parametrize('twice', [None, 0, 1, 2, 3])
@pytest.mark.parametrize('slow_close', [False, True])
async def test_cancel_disconnect_anywhere(twice, slow_close):
    for count in range(30):
        async with running(latency=0.001 if count % 2 else 0) as discord:
            vc = await discord.a.connect(timeout=5)
            if slow_close:
                discord.gates['close'].clear()
            leaving = asyncio.ensure_future(vc.disconnect())
            await turns(count)
            in_time = leaving.cancel()
            if twice is not None:
                await turns(twice)
                in_time = leaving.cancel() or in_time
            discord.gates['close'].set()
            error = await outcome(leaving)
            assert error is None or cancelled(error)
            if count > 0:  # A task cancelled before it starts does nothing.
                await nothing_left(discord)
                assert not in_time or cancelled(error)


async def test_cancel_move_anywhere():
    for count in range(30):
        async with running(latency=0) as discord:
            vc = await discord.a.connect(timeout=5)
            moving = asyncio.ensure_future(vc.move_to(discord.b))
            await turns(count)
            moving.cancel()
            await outcome(moving)
            await quiet(discord)
            await until(lambda: discord.served(vc))
            await vc.move_to(discord.a)
            assert discord.place == A and discord.served(vc)


@pytest.mark.parametrize('step', ['open', 'handshake'])
@pytest.mark.parametrize('count', [1, 3])
async def test_a_new_server_while_joining(step, count):
    async with running() as discord:
        discord.gates[step].clear()
        joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=2)))
        await until(lambda: discord.registered and discord.registered._connection.state.value > 3)
        await quiet(discord)
        for _ in range(count):  # The channel stays the same, so no state event comes.
            discord.token += 1
            discord.event('server', discord.token)
        await quiet(discord)
        discord.gates[step].set()
        assert await joining is None
        assert discord.served(discord.registered)
        assert discord.ops == [A]


@pytest.mark.parametrize('when', ['before the first join', 'between two joins'])
async def test_move_while_no_join_is_out(when):
    async with running() as discord:
        if when == 'between two joins':
            discord.rejections = 1
        joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=4)))
        if when == 'between two joins':
            await until(lambda: discord.ops == [A, None])
            await quiet(discord)
        else:
            await until(lambda: discord.registered is not None)
        moving = asyncio.ensure_future(outcome(discord.registered.move_to(discord.b, timeout=4)))
        assert await joining is None
        assert await moving is None
        assert discord.served(discord.registered) and discord.place == B


@pytest.mark.parametrize('closes', [True, False])
@pytest.mark.parametrize('latency', [0, 0.02])
async def test_the_server_event_comes_first(closes, latency):
    async with running(latency=latency) as discord:
        discord.state_first = False
        discord.closes_moved_sockets = closes
        vc = await discord.a.connect(timeout=1)
        for channel in (discord.b, discord.a):
            await vc.move_to(channel, timeout=1)
            await quiet(discord)
            await until(lambda: discord.served(vc))
        discord.move(B)
        await quiet(discord)
        await until(lambda: discord.served(vc) and discord.place == B)


# Whatever raises, nothing is left over.


@pytest.mark.parametrize('what', ['join', 'open', 'leave', 'close', 'stop'])
@pytest.mark.parametrize('error', [ConnectionResetError('down'), RuntimeError('bug')])
async def test_errors(what, error, monkeypatch):
    def fail(*_, **__):
        raise error

    async def fail_async(*_, **__):
        raise error

    async with running() as discord:
        if what in ('join', 'open'):
            if what == 'join':
                voice_state = discord.client.ws.voice_state
                discord.client.ws.voice_state = fail_async
            else:
                monkeypatch.setattr('discord.gateway.DiscordVoiceWebSocket.from_connection_state', fail_async)
            assert await outcome(discord.a.connect(timeout=0.5)) is error
            if what == 'join':
                discord.client.ws.voice_state = voice_state
            await nothing_left(discord)
            return

        vc = await discord.a.connect(timeout=0.3)
        if what == 'leave':
            discord.client.ws.voice_state = fail_async
        elif what == 'close':
            end = discord.sockets[-1].end
            discord.sockets[-1].close = lambda *_: (end(1000), fail())
        else:
            vc._connection.voice_client = Wrapped(vc, fail)
        failure = await outcome(vc.disconnect())
        assert failure is (error if what == 'stop' else None)
        assert discord.registered is None
        await until(lambda: not readers() and not voice_tasks())


class Wrapped:
    """`vc`, but stop() raises when the connection calls it."""

    def __init__(self, vc, stop):
        self.vc, self.stop = vc, stop

    def __getattr__(self, name):
        return getattr(self.vc, name)


async def test_a_failing_stop_does_not_hang_connect():
    class Client(VoiceClient):
        def stop(self):
            raise RuntimeError('bug in a subclass')

    async with running() as discord:
        discord.rejections = 1
        assert await outcome(asyncio.wait_for(discord.a.connect(cls=Client, reconnect=False), 2)) is not None
        assert discord.registered is None


# User code that calls the library from its events.


async def test_calls_from_a_voice_state_event():
    async with running() as discord:
        results = []

        async def on_voice_state_update(member, before, after):
            if after.channel is None and before.channel is not None:
                results.append(await outcome(vc.disconnect()))
                results.append(await outcome(vc.move_to(discord.b)))
                results.append(await outcome(discord.b.connect(timeout=1)))

        vc = await discord.a.connect(timeout=0.5)
        discord.client.on_voice_state_update = on_voice_state_update
        discord.kick()
        await until(lambda: len(results) == 3)
        assert results[0] is None and isinstance(results[1], ClientException) and results[2] is None
        assert discord.place == B and discord.served(discord.registered)


async def test_reconnecting_from_the_event_of_a_move():
    async with running() as discord:
        done = []

        async def on_voice_state_update(member, before, after):
            if after.channel == discord.b and not done:
                done.append(await outcome(vc.move_to(discord.a)))

        vc = await discord.a.connect(timeout=0.5)
        discord.client.on_voice_state_update = on_voice_state_update
        discord.move(B)
        await until(lambda: done)
        await until(lambda: discord.place == A and discord.served(vc))
        assert done == [None]


async def test_disconnect_from_after():
    """`after` runs in the player's thread, also when disconnect() stops the player."""

    class Player:
        def __init__(self, after):
            self.after = after

        def stop(self):
            threading.Thread(target=self.after).start()

    async with running() as discord:
        vc = await discord.a.connect(timeout=0.5)
        loop = asyncio.get_running_loop()
        results = []

        def after():
            results.append(asyncio.run_coroutine_threadsafe(vc.disconnect(), loop).result(2))

        vc._player = Player(after)
        await vc.disconnect()
        await until(lambda: results == [None])
        await nothing_left(discord)


@pytest.mark.parametrize('when', ['connecting', 'connected'])
async def test_disconnect_from_the_websocket_hook(when):
    """Extensions give the voice websocket a hook, which the connector or the runner awaits."""
    async with running() as discord:
        asked = []

        def hook():
            asked.append(asyncio.ensure_future(asyncio.sleep(0)))

        discord.on_handshake = hook
        original = discord.open_socket

        async def open_socket(connection, **kwargs):
            socket = await original(connection, **kwargs)
            poll_event = socket.poll_event

            async def poll_and_disconnect():
                if (socket.secret_key is not None) == (when == 'connected'):
                    await connection.voice_client.disconnect()
                await poll_event()

            socket.poll_event = poll_and_disconnect
            return socket

        from discord.gateway import DiscordVoiceWebSocket

        DiscordVoiceWebSocket.from_connection_state = open_socket
        await outcome(asyncio.wait_for(discord.a.connect(timeout=0.5), 2))
        await nothing_left(discord)


# Other clients


class Protocol(VoiceProtocol):
    """Like the clients of Lavalink libraries."""

    def __init__(self, client, channel):
        super().__init__(client, channel)
        self.heard = []

    async def on_voice_state_update(self, data):
        self.heard.append(data['channel_id'])

    async def on_voice_server_update(self, data):
        self.heard.append('server')

    async def connect(self, *, timeout, reconnect, self_deaf=False, self_mute=False):
        await self.channel.guild.change_voice_state(channel=self.channel)
        while len(self.heard) < 2:
            await asyncio.sleep(0.001)

    async def disconnect(self, *, force=False):
        await self.channel.guild.change_voice_state(channel=None)
        self.cleanup()


async def test_a_custom_protocol():
    async with running() as discord:
        first = await discord.a.connect(cls=Protocol)
        assert first.heard == [str(A), 'server'] and discord.registered is first
        await first.disconnect()
        assert discord.registered is None
        await quiet(discord)
        second = await discord.a.connect(cls=VoiceClient, timeout=0.5)
        first.cleanup()
        assert discord.registered is second and discord.served(second)


class Receiver(VoiceClient):
    """Overrides what voice receive extensions do, with their signatures."""

    def __init__(self, client, channel):
        super().__init__(client, channel)
        self.calls = []

    async def on_voice_state_update(self, data):
        before = self.channel.id
        await super().on_voice_state_update(data)
        self.calls.append(('state', before, self.channel.id))

    async def on_voice_server_update(self, data):
        await super().on_voice_server_update(data)
        self.calls.append('server')

    async def disconnect(self, *, force=False):
        self.calls.append('disconnect')
        await super().disconnect(force=force)
        self.calls.append('disconnected')

    def stop(self):
        self.calls.append('stop')
        super().stop()

    def cleanup(self):
        self.calls.append('cleanup')
        super().cleanup()


async def test_a_subclass_sees_the_same_calls_as_today():
    async with running() as discord:
        vc = await discord.a.connect(cls=Receiver, timeout=0.5)
        await vc.move_to(discord.b)
        await vc.disconnect()
        assert vc.calls == [
            ('state', A, A),
            'server',
            ('state', A, B),
            'server',
            'disconnect',
            'stop',
            'stop',
            ('state', B, B),
            'cleanup',
            'cleanup',
            'disconnected',
        ]


async def test_an_ended_client_can_be_deleted():
    logging.disable()  # pytest keeps logged errors, and those refer to the client.
    async with running() as discord:
        discord.rejections = 1
        vc = None

        class Client(VoiceClient):
            def __init__(self, *args):
                nonlocal vc
                super().__init__(*args)
                vc = weakref.ref(self)

        error = await outcome(discord.a.connect(cls=Client, reconnect=False, timeout=0.5))
        assert error is not None
        del error
        await nothing_left(discord)
        discord.sockets.clear()
        await asyncio.sleep(0.5)
        gc.collect()
        assert vc() is None
    logging.disable(logging.NOTSET)


async def test_closing_the_client_sends_the_leave():
    for reads in (True, False):
        async with running() as discord:
            await discord.a.connect(timeout=30)
            waiting = asyncio.ensure_future(outcome(discord.registered.move_to(discord.b)))
            await turns(2)
            discord.reads = reads
            await asyncio.wait_for(discord.client.close(), 2)
            assert discord.ops[-1] is None and discord.place is None
            assert discord.registered is None
            assert isinstance(await asyncio.wait_for(waiting, 1), ClientException)


async def test_closing_while_somebody_waits_for_the_leave():
    async with running() as discord:
        vc = await discord.a.connect(timeout=30)
        discord.reads = False
        leaving = asyncio.ensure_future(vc.disconnect())
        await turns(5)
        await asyncio.wait_for(discord.client.close(), 2)
        leaving.cancel()
        assert cancelled(await outcome(leaving))
        assert discord.registered is None


# Everything at once


@pytest.mark.parametrize('seed', range(40))
async def test_random(seed):
    rng = random.Random(seed)
    async with running(latency=0.002) as discord:
        old = []
        loop = asyncio.get_running_loop()
        end = loop.time() + 0.8

        async def user():
            while loop.time() < end:
                vc = discord.registered
                if vc is not None:
                    old.append(vc)
                call = rng.choice(['connect', 'connect', 'move', 'move', 'disconnect', 'old'])
                channel = rng.choice([discord.a, discord.b])
                if call == 'connect':
                    coro = channel.connect(timeout=0.2)
                elif call == 'move' and vc:
                    coro = vc.move_to(channel, timeout=0.1)
                elif call == 'disconnect' and vc:
                    coro = vc.disconnect(force=rng.random() < 0.5)
                elif call == 'old' and old:
                    coro = rng.choice(old).disconnect(force=rng.random() < 0.5)
                else:
                    await asyncio.sleep(0)
                    continue
                task = asyncio.ensure_future(outcome_of(coro))
                if rng.random() < 0.4:
                    await asyncio.sleep(rng.random() * 0.01)
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                await asyncio.sleep(rng.random() * 0.02)

        async def outcome_of(coro):
            await coro

        async def trouble():
            while loop.time() < end:
                await asyncio.sleep(rng.random() * 0.05)
                what = rng.choice(['kick', 'move', 'drop', 'reject'])
                if what == 'kick':
                    discord.kick()
                elif what == 'move' and discord.place:
                    discord.move(A + B - discord.place)
                elif what == 'drop' and discord.sockets:
                    discord.sockets[-1].end(1006)
                elif what == 'reject':
                    discord.rejections = 1

        await asyncio.gather(user(), user(), user(), trouble())
        discord.rejections = 0
        # A registered client recovers or goes away. One that isn't registered leaves nothing behind.
        await until(lambda: discord.served(discord.registered) if discord.registered else discord.place is None, timeout=20)
        if discord.registered:
            await discord.registered.disconnect(force=True)
        await nothing_left(discord)
