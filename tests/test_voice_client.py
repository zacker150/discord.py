"""What a program sees of voice clients: connect, move_to, disconnect and Client.close, at once and cancelled anywhere.

Discord is `Call` of tests/fakes. The sections have the names of the bugs in specs/voice-client-api/README.md.
"""

import asyncio
import collections
import gc
import json
import logging
import socket
import sys
import threading
import time
import weakref
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest

pytest.importorskip('nacl')
pytest.importorskip('davey')

from discord import ClientException, ConnectionClosed, VoiceClient, VoiceProtocol
from discord.backoff import ExponentialBackoff
from discord.gateway import DiscordVoiceWebSocket, VoiceKeepAliveHandler
from discord.voice_state import ConnectionFlowState, SocketReader, VoiceConnectionState
from fakes.clock import fake_clock, settle, until
from fakes.voice import CONNECT, HELLO, SERVER, STATE, Call, Frame, VoiceRules

A, B = 100, 101


class Discord(Call):
    """`Call` with a delay for its events, for any number of voice clients one after the other."""

    def __init__(self, latency=0.01):
        super().__init__(memory=True, wait_reader=False)
        self.latency = latency
        self.jitter = None  # A function: how much longer the next event takes. Each kind stays in order.
        self.full = False  # The channels are full for the bot. Moderators can still move it.
        # The voice server hangs up when the bot leaves or is moved. Otherwise the library hears of that first.
        self.closes_sockets = True
        self.told = 0  # The voice server of the channel that the client was last told of.
        self._servers = []  # The same for the state events that are on their way.
        self._allocations = {}  # Of each voice server that Discord has named.
        self._due = collections.deque()
        self._last = {}
        update = self.place.update

        def update_place(data, **options):
            if not self.closes_sockets:
                self.place.link = None
            return update(data, **{'full': self.full, **options})

        self.place.update = update_place

    async def start(self):
        await super().start()
        self.reader.stop()  # Of `self.bot`. These tests call connect() of a channel, which makes another client.
        self.a, self.b = self.guild.get_channel(A), self.guild.get_channel(B)

        async def initial_connection(ws, ready):
            self.state = ws._connection
            await self.memory_ready(ready)

        self.rules.reject = self._reject
        self._patch = patch.object(DiscordVoiceWebSocket, 'initial_connection', initial_connection)
        self._patch.start()

    async def shutdown(self):
        if isinstance(self.registered, VoiceClient):
            self.state = self.registered._connection
        try:
            await super().shutdown()
        finally:
            self._patch.stop()
            for thread in threading.enumerate():
                if isinstance(thread, VoiceKeepAliveHandler):
                    thread.stop()  # `Call` stops those of one client.
                    await asyncio.get_running_loop().run_in_executor(None, thread.join)

    async def connect(self, url, **kwargs):
        """The voice server from before a move still answers."""
        await self.gates['open'].wait()
        name = urlsplit(url).netloc
        link = await super().connect(url.replace(name, self.place.endpoint), **kwargs)
        link.known = self._allocations[name]
        return link

    def _unaware(self):
        """The news of a move, or of having left voice, is still on its way to the client."""
        if self.channel is None:
            return (STATE, None) in [(name, data.get('channel_id')) for name, data in self.pending]
        news = (SERVER, self.place.token, self.place.endpoint)
        return news in [(name, data.get('token'), data.get('endpoint')) for name, data in self.pending]

    def _reject(self, code, reason):
        """Close the websocket, which breaks Discord's rules unless the client can't know better yet."""
        if code in (4004, 4006) and self._unaware():
            return self.rules.close(code)
        return VoiceRules.reject(self.rules, code, reason)

    def queue(self, events):
        for name, data in events:
            if name == STATE:
                self._servers.append(self.place.generation)
            elif data['endpoint']:
                self._allocations[data['endpoint']] = self.place.generation
        if self.hold or not self.latency:
            return super().queue(events)
        loop = asyncio.get_running_loop()
        for event in events:
            self.pending.append(event)
            if self.jitter:
                kind = event[0]
                at = loop.time() + self.latency + self.jitter()
                at = self._last[kind] = max(at, self._last.get(kind, 0) + 1e-6)
                loop.call_at(at, self.arrive, event)
            else:  # Those of the same moment arrive together, before the library reacts to any.
                self._due.append(event)
                loop.call_later(self.latency, lambda: self.arrive(self._due.popleft()))

    def arrive(self, event):
        if event in self.pending and event[0] == STATE:
            self.told = self._servers.pop(0)
        super().arrive(event)

    async def deliver(self, count=1):
        """Deliver the next events that are held back, together."""
        for _ in range(count):
            self.arrive(self.pending[0])
        await settle()

    def move(self, channel_id):
        """A moderator moves the bot."""
        self.queue(self.place.join(channel_id, move_members=True))

    def kick(self):
        self.queue(self.place.join(None))

    def new_server(self):
        """The voice server changes. The bot stays in its channel."""
        self.queue([self.allocate()])

    # What the tests ask

    @property
    def channel(self):
        """Where Discord has the bot."""
        return self.place.channel and int(self.place.channel)

    @property
    def registered(self):
        return self.guild.voice_client

    def healthy(self, link):
        return link is self.link and link.authenticated and link.known == self.place.generation

    def served(self, vc):
        """Discord and the library agree that `vc` is connected."""
        connection = vc._connection
        if not vc.is_connected() or not connection.ws or connection.socket.fileno() == -1:
            return False
        return self.healthy(connection.ws.ws) and vc.channel.id == self.channel

    def followed(self, vc):
        """`vc` is connected to the voice server of the channel that it was last told of, or to a later one."""
        return vc.is_connected() and vc._connection.ws.ws.known >= self.told


stopped = weakref.WeakSet()


@pytest.fixture(autouse=True)
def watch_readers(monkeypatch):
    start, stop = SocketReader.start, SocketReader.stop

    def start_and_wait(self):
        # Until the thread really runs, stop() has no effect on it, and here no time passes.
        start(self)
        while self._idle_paused:
            time.sleep(0.0001)

    def note_and_stop(self):
        stopped.add(self)
        stop(self)

    monkeypatch.setattr(SocketReader, 'start', start_and_wait)
    monkeypatch.setattr(SocketReader, 'stop', note_and_stop)
    yield
    # Those of a failed test shouldn't fail the next one.
    for reader in readers():
        reader.stop()


@pytest.fixture(autouse=True)
def long_backoff(monkeypatch):
    # It's random. If it's shorter than events take to arrive, the client can take a kick for the answer to its leave.
    delay = ExponentialBackoff.delay
    monkeypatch.setattr(ExponentialBackoff, 'delay', lambda self: max(delay(self), 0.1))


def readers():
    """Socket readers that nobody has stopped."""
    threads = threading.enumerate()
    return [thread for thread in threads if isinstance(thread, SocketReader) and thread not in stopped]


def voice_tasks():
    names = ('Voice connector', 'Voice websocket poller')
    return [task for task in asyncio.all_tasks() if task.get_name() in names]


async def soon(condition, timeout=2):
    """Wait for something that must happen."""
    await asyncio.wait_for(until(condition), timeout)


async def quiet(discord):
    """Wait until every event has arrived, and its handler has run as far as it can."""
    await soon(lambda: not discord.pending)
    await settle()


async def nothing_left(discord):
    await quiet(discord)
    await soon(lambda: not readers() and not voice_tasks())
    assert discord.registered is None
    assert discord.channel is None
    assert all(link.ended.is_set() for link in discord.links)


def without_endpoint(event):
    """Discord says so that the voice server is gone, and that another event follows."""
    name, data = event
    return name, {**data, 'endpoint': None}


async def outcome(awaitable):
    """What awaiting this raises, or None."""
    try:
        await awaitable
    except (Exception, asyncio.CancelledError) as exc:
        return exc


def cancelled(error):
    return isinstance(error, asyncio.CancelledError)


async def turns(count):
    for _ in range(count):
        await asyncio.sleep(0)


@fake_clock
async def test_the_basics():
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=0.5)
        assert discord.served(vc)
        await vc.move_to(discord.b, timeout=0.5)
        assert discord.served(vc) and discord.channel == B
        discord.link.end(1006)
        await soon(lambda: len(discord.links) == 3 and discord.served(vc), 5)
        await vc.disconnect()
        assert discord.registered is None and discord.channel is None
        assert discord.served(await discord.a.connect(timeout=0.5))


# --- cancel ---------------------------------------------------------------------


@pytest.mark.parametrize('when', ['before it starts', 'while joining', 'as it finishes'])
@fake_clock
async def test_cancelling_connect_disconnects(when, monkeypatch):
    async with Discord() as discord:
        joining = asyncio.ensure_future(discord.a.connect(timeout=0.5))
        if when == 'as it finishes':
            speak = DiscordVoiceWebSocket.speak

            async def speak_and_cancel(*args):  # The last step of the handshake.
                # The library's own task ends in this turn of the loop. The caller hears of it in the next one.
                asyncio.get_running_loop().call_soon(joining.cancel)
                await speak(*args)

            monkeypatch.setattr(DiscordVoiceWebSocket, 'speak', speak_and_cancel)
        else:
            await asyncio.sleep(0 if when == 'before it starts' else 0.005)
            joining.cancel()
        error = await outcome(joining)
        monkeypatch.undo()
        if when == 'as it finishes' and error is None:
            assert discord.served(discord.registered)  # It had finished.
            return
        assert cancelled(error)
        await nothing_left(discord)
        await discord.a.connect(timeout=0.5)


@pytest.mark.parametrize('during', ['join', 'open', 'handshake'])
@fake_clock
async def test_cancelling_connect_does_not_wait_for_discord(during):
    async with Discord(latency=0.1) as discord:
        discord.full = during == 'join'
        discord.gates[during].clear()
        joining = asyncio.ensure_future(discord.a.connect(timeout=5))
        await asyncio.sleep(0.2)
        loop = asyncio.get_running_loop()
        started = loop.time()
        joining.cancel()
        assert cancelled(await outcome(joining))
        assert loop.time() - started < 0.1
        discord.full = False
        discord.gates[during].set()
        await discord.a.connect(timeout=5)
        sent = len(discord.ops)
        await asyncio.sleep(5)
        assert discord.served(discord.registered) and len(discord.ops) == sent  # The first client is gone.


@pytest.mark.parametrize('twice', [None, 0, 1, 2, 3, 5])
@fake_clock
async def test_cancel_connect_anywhere(twice):
    finished = 0
    for count in range(60):
        async with Discord(latency=0) as discord:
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


# --- restart --------------------------------------------------------------------


@fake_clock
async def test_a_move_does_not_end_connect():
    async with Discord() as discord:
        discord.gates['handshake'].clear()
        joining = asyncio.ensure_future(discord.a.connect(timeout=1))
        await soon(lambda: discord.links)
        discord.move(B)
        await quiet(discord)
        discord.gates['handshake'].set()
        assert await outcome(joining) is None  # Nobody cancelled it.
        assert discord.served(discord.registered)


# --- joining --------------------------------------------------------------------


@pytest.mark.parametrize('during', ['retry', 'open'])
@fake_clock
async def test_disconnecting_ends_the_first_join(during):
    async with Discord() as discord:
        if during == 'retry':
            discord.plan.append(4006)
        else:
            discord.gates['open'].clear()
        joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=5)))
        if during == 'retry':
            await soon(lambda: discord.ops == [A, None])
        else:
            await soon(lambda: discord.registered and discord.registered._connection.state.name == 'got_both_voice_updates')
        await discord.registered.disconnect(force=True)
        discord.gates['open'].set()
        discord.ops.clear()
        await asyncio.sleep(2.2)
        assert A not in discord.ops
        assert joining.done()


@pytest.mark.parametrize(
    'during', ['the first join', 'a rejected join', 'a reconnect', 'the connection', 'a dropped connection']
)
@fake_clock
async def test_a_lost_cancellation_does_not_bring_the_client_back(during, monkeypatch):
    # Before Python 3.12, asyncio.wait_for can lose one. Receiving from the voice websocket uses it.
    async with Discord() as discord:
        lose, polls = False, 0
        poll_event = DiscordVoiceWebSocket.poll_event

        async def poll(ws):
            nonlocal polls
            polls += 1
            if polls > 1000:  # It never gives way to other tasks, so without a limit it would hang the test.
                raise RuntimeError('the client goes on receiving from a closed websocket')
            try:
                await poll_event(ws)
            except asyncio.CancelledError:
                if not lose:
                    raise
                discord.gates['handshake'].set()
                if during == 'a rejected join':
                    ws.ws.end(4006)
                elif during == 'a dropped connection':
                    ws.ws.end(1006)
                else:  # What it had received was enough to go on.
                    ws._connection.ip, ws.secret_key = '127.0.0.1', b'key'

        monkeypatch.setattr(DiscordVoiceWebSocket, 'poll_event', poll)
        discord.closes_sockets = False
        if during in ('the first join', 'a rejected join'):
            discord.gates['handshake'].clear()
            asyncio.ensure_future(outcome(discord.a.connect(timeout=5)))
            await soon(lambda: discord.links)
        else:
            await discord.a.connect(timeout=5)
            if during == 'a reconnect':
                discord.gates['handshake'].clear()
                discord.link.end(1006)
                await soon(lambda: len(discord.links) == 2, 5)
        await quiet(discord)
        vc, lose = discord.registered, True
        if during in ('a rejected join', 'a dropped connection'):
            discord.gates['sent'].clear()  # So that the websocket ends before the library closes it.
        leaving = asyncio.ensure_future(vc.disconnect())
        await settle()
        discord.gates['sent'].set()
        await leaving
        lose = False
        await asyncio.sleep(10)
        assert not vc.is_connected()
        assert discord.ops[-1] is None
        await nothing_left(discord)


# --- handler --------------------------------------------------------------------


@pytest.mark.parametrize('event', ['a move', 'a new server'])
@fake_clock
async def test_an_event_does_not_bring_a_disconnected_client_back(caplog, event):
    gc.collect()  # An unretrieved error of an earlier test is logged now, not in the middle of this one.
    caplog.clear()
    async with Discord() as discord:
        discord.gates['handshake'].clear()
        asyncio.ensure_future(outcome(discord.a.connect(timeout=0.5)))
        await soon(lambda: discord.links)
        discord.gates['close'].clear()
        discord.closes_sockets = False
        if event == 'a move':
            discord.move(B)
        else:
            discord.new_server()
        await quiet(discord)  # The library is closing the socket, to start over.
        vc = discord.registered
        await vc.disconnect(force=True)
        discord.ops.clear()
        discord.gates['close'].set()
        await asyncio.sleep(0.1)
        assert discord.ops == []
        assert vc._connection.socket.fileno() == -1  # Closed.
        assert not caplog.records


@fake_clock
async def test_an_old_event_does_not_restart_the_connection():
    async with Discord() as discord:
        discord.closes_sockets = False
        discord.gates['handshake'].clear()
        discord.gates['close'].clear()
        asyncio.ensure_future(outcome(discord.a.connect(timeout=0.5)))
        await soon(lambda: discord.links)
        discord.move(B)  # Its handler closes the websocket, which takes a while.
        await quiet(discord)
        discord.gates['handshake'].set()
        discord.move(A)
        await soon(lambda: discord.registered and discord.served(discord.registered))
        discord.gates['close'].set()  # The first handler goes on, but there's nothing left to do.
        await asyncio.sleep(0.7)
        assert discord.registered and discord.served(discord.registered)


@fake_clock
async def test_a_disconnected_client_cannot_connect_again():
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        await vc.disconnect()
        discord.ops.clear()
        with pytest.raises(ClientException):
            await vc.connect(timeout=5, reconnect=True)
        await asyncio.sleep(1)
        assert discord.ops == []


# --- force ----------------------------------------------------------------------


@fake_clock
async def test_disconnecting_while_reconnecting():
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=0.3)
        discord.gates['open'].clear()
        discord.link.end(1006)
        await soon(lambda: not vc.is_connected(), 5)
        await vc.disconnect()
        assert discord.registered is None
        await asyncio.sleep(0.1)
        assert discord.channel is None
        assert vc._connection._runner.done()


# --- evict ----------------------------------------------------------------------


@fake_clock
async def test_an_old_client_leaves_the_new_one_alone():
    async with Discord() as discord:
        old = await discord.a.connect(timeout=0.5)
        await old.disconnect()
        new = await discord.a.connect(timeout=0.5)
        await old.disconnect()
        assert discord.registered is new


@fake_clock
async def test_an_old_client_leaves_the_new_one_connected():
    async with Discord() as discord:
        old = await discord.a.connect(timeout=0.5)
        await old.disconnect()
        new = await discord.a.connect(timeout=0.5)
        await old.disconnect(force=True)
        await asyncio.sleep(0.1)
        assert discord.registered is new and discord.served(new)


@fake_clock
async def test_two_tasks_disconnect():
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=0.5)

        async def restart():
            await vc.disconnect()
            return await discord.a.connect(timeout=0.5)

        for _ in range(30):  # Which of the two goes on first is random.
            new, _ = await asyncio.gather(restart(), vc.disconnect(force=True), return_exceptions=True)
            assert discord.registered is not None
            assert discord.registered is new
            vc = new


@fake_clock
async def test_disconnect_returns_once_discord_has_answered():
    async with Discord(latency=0.1) as discord:
        vc = await discord.a.connect(timeout=30)
        loop = asyncio.get_running_loop()
        started = loop.time()
        await vc.disconnect()
        assert not discord.pending and loop.time() - started < 1


@fake_clock
async def test_a_second_disconnect_waits_for_the_first():
    async with Discord(latency=0.1) as discord:
        vc = await discord.a.connect(timeout=5)
        first = asyncio.ensure_future(vc.disconnect())
        await asyncio.sleep(0.01)
        await vc.disconnect()
        assert discord.registered is None and not discord.pending
        assert discord.ops == [A, None]
        await first


# --- stale ----------------------------------------------------------------------


@pytest.mark.parametrize('why', ['timeout', 'rejected'])
@fake_clock
async def test_connecting_after_a_failed_join(why):
    async with Discord() as discord:
        if why == 'timeout':
            discord.gates['handshake'].clear()
        else:
            discord.plan.append(4006)
        failure = await outcome(discord.a.connect(timeout=0.2, reconnect=False))
        assert failure is not None
        discord.gates['handshake'].set()
        await discord.a.connect(timeout=0.5)
        assert discord.served(discord.registered)


@fake_clock
async def test_a_kick_after_a_failed_leave_is_noticed():
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        voice_state = discord.voice_state

        async def fail_to_leave(guild_id, channel_id, *args, **kwargs):
            if channel_id is None:
                raise ConnectionResetError('down')
            await voice_state(guild_id, channel_id, *args, **kwargs)

        discord.voice_state = fail_to_leave
        discord.link.end(1006)
        await soon(lambda: discord.ops == [A, A], 5)
        await quiet(discord)
        discord.kick()
        await quiet(discord)
        assert discord.registered is None
        assert not vc.is_connected()


@fake_clock
async def test_connecting_while_a_reconnect_is_unanswered():
    """A known limit: Discord's events don't say which client they are for. Only the first attempt may fail."""
    async with Discord(latency=0.05) as discord:
        vc = await discord.a.connect(timeout=0.5)
        discord.ops.clear()
        discord.link.end(1006)
        await soon(lambda: discord.ops == [None, A], 5)  # It has left and joined again, and heard of neither.
        await asyncio.sleep(0.001)
        await vc.disconnect(force=True)
        # It gets the answers to the old client's join and leave.
        await outcome(discord.a.connect(timeout=0.5))
        if discord.registered:
            await discord.registered.disconnect()
        await discord.a.connect(timeout=0.5)


# --- shutdown -------------------------------------------------------------------


@fake_clock
async def test_closing_the_client_does_not_wait_for_events():
    async with Discord() as discord:
        await discord.a.connect(timeout=1)
        discord.hold = True  # Ctrl+C has cancelled the task that reads the gateway.
        loop = asyncio.get_running_loop()
        started = loop.time()
        await discord.client.close()
        assert loop.time() - started < 0.5


@fake_clock
async def test_closing_the_client_sends_the_leave():
    for reads in (True, False):
        async with Discord() as discord:
            await discord.a.connect(timeout=30)
            waiting = asyncio.ensure_future(outcome(discord.registered.move_to(discord.b)))
            await turns(2)
            discord.hold = not reads
            await asyncio.wait_for(discord.client.close(), 2)
            assert discord.ops[-1] is None and discord.channel is None
            assert discord.registered is None
            assert isinstance(await asyncio.wait_for(waiting, 1), ClientException)


@fake_clock
async def test_closing_while_somebody_waits_for_the_leave():
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=30)
        discord.hold = True
        leaving = asyncio.ensure_future(vc.disconnect())
        await settle()
        await asyncio.wait_for(discord.client.close(), 2)
        leaving.cancel()
        assert cancelled(await outcome(leaving))
        assert discord.registered is None


# --- silent ---------------------------------------------------------------------


@fake_clock
async def test_a_move_that_times_out_raises():
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=0.5)
        discord.full = True
        assert isinstance(await outcome(vc.move_to(discord.b, timeout=0.05)), asyncio.TimeoutError)


# --- arrive ---------------------------------------------------------------------


@fake_clock
async def test_a_move_returns_in_the_new_channel():
    async with Discord(latency=0.05) as discord:
        vc = await discord.a.connect(timeout=0.5)
        discord.full = True
        first = asyncio.ensure_future(vc.move_to(discord.b, timeout=0.05))
        await asyncio.sleep(0.02)
        second = asyncio.ensure_future(outcome(vc.move_to(discord.b, timeout=0.3)))
        await outcome(first)
        await asyncio.sleep(0.02)
        # The first one gave up and put the state back to connected, in the old channel.
        assert not second.done()


@fake_clock
async def test_a_move_whose_state_event_comes_last():
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        discord.place.state_first = False
        discord.hold = True
        moving = asyncio.ensure_future(vc.move_to(discord.b, timeout=None))
        await settle()
        await discord.deliver()
        assert len(discord.links) == 2 and vc.is_connected()
        await discord.deliver()
        assert moving.done() and discord.served(vc)


# --- halves ---------------------------------------------------------------------


@pytest.mark.parametrize('first', ['state', 'server'])
@pytest.mark.parametrize('before', ['nothing', 'a new server', 'a new server and a failed request', 'a move'])
@fake_clock
async def test_a_move_returns_on_the_new_server(before, first):
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        target = discord.b
        if before.startswith('a new server'):  # An event that belongs to no move.
            discord.new_server()
        elif before == 'a move':
            await vc.move_to(discord.b, timeout=5)
            target = discord.a
        await quiet(discord)
        await soon(lambda: discord.served(vc))
        if before.endswith('a failed request'):
            with patch.object(discord, 'voice_state', side_effect=ConnectionResetError):
                assert isinstance(await outcome(vc.move_to(target, timeout=5)), ConnectionResetError)
        discord.place.state_first = first == 'state'
        discord.hold = True  # The test delivers the events.
        moving = asyncio.ensure_future(vc.move_to(target, timeout=5))
        await settle()
        assert not moving.done()
        await discord.deliver()
        await settle()
        assert not moving.done()
        discord.gates['handshake'].clear()
        await discord.deliver()
        await settle()
        if first == 'state':
            assert not moving.done() and not vc.is_connected()  # It still has to connect.
        discord.gates['handshake'].set()
        await moving
        assert discord.served(vc)


@fake_clock
async def test_starting_over_opens_one_udp_socket(monkeypatch):
    opened = []

    class Socket(socket.socket):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            opened.append(self)

    async with Discord() as discord:
        monkeypatch.setattr('discord.voice_state.socket.socket', Socket)
        discord.gates['handshake'].clear()
        joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=5)))
        await soon(lambda: discord.links)
        discord.hold = True
        discord.move(B)
        for event in list(discord.pending):
            discord.arrive(event)
            await settle()
            assert sum(sock.fileno() != -1 for sock in opened) <= 1
        discord.hold = False
        discord.gates['handshake'].set()
        assert await joining is None
        assert discord.served(discord.registered)
        assert sum(sock.fileno() != -1 for sock in opened) == 1


# --- pending --------------------------------------------------------------------


@fake_clock
async def test_moving_to_the_current_channel():
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        await vc.move_to(discord.a)
        assert discord.ops == [A]
        discord.gates['open'].clear()
        discord.link.end(1006)
        await soon(lambda: not vc.is_connected())
        moving = asyncio.ensure_future(vc.move_to(discord.a))
        await asyncio.sleep(1)
        assert not moving.done()  # It isn't connected there.
        discord.gates['open'].set()
        await moving
        assert discord.served(vc)


# --- gone -----------------------------------------------------------------------


@fake_clock
async def test_a_kick_ends_a_move():
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=0.5)
        discord.full = True
        moving = asyncio.ensure_future(outcome(vc.move_to(discord.b, timeout=None)))
        await asyncio.sleep(0.02)
        discord.kick()
        await asyncio.sleep(0.5)
        assert discord.registered is None
        assert isinstance(moving.result(), ClientException)


@fake_clock
async def test_a_disconnected_client_cannot_move():
    async with Discord(latency=0.05) as discord:
        vc = await discord.a.connect(timeout=0.5)
        leaving = asyncio.ensure_future(vc.disconnect())
        await asyncio.sleep(0.01)
        assert isinstance(await outcome(vc.move_to(discord.b, timeout=0.3)), ClientException)
        await leaving
        assert discord.channel is None


# --- swallow --------------------------------------------------------------------


@fake_clock
async def test_a_cancelled_disconnect_raises():
    async with Discord(latency=0.1) as discord:
        vc = await discord.a.connect(timeout=1)
        leaving = asyncio.ensure_future(vc.disconnect())
        await asyncio.sleep(0.02)
        leaving.cancel()
        assert cancelled(await outcome(leaving))


@pytest.mark.parametrize('waits_for', ['close', 'leave'])
@fake_clock
async def test_a_cancelled_disconnect_cleans_up_at_once(waits_for):
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=30)
        discord.hold = True
        if waits_for == 'close':
            discord.closes_sockets = False
            discord.gates['close'].clear()
        loop = asyncio.get_running_loop()
        leaving = asyncio.ensure_future(vc.disconnect())
        await asyncio.sleep(1)
        started = loop.time()
        leaving.cancel()
        assert cancelled(await outcome(leaving))
        assert loop.time() - started < 0.1
        assert discord.registered is None


@pytest.mark.parametrize('twice', [None, 0, 1, 2, 3])
@pytest.mark.parametrize('slow_close', [False, True])
@fake_clock
async def test_cancel_disconnect_anywhere(twice, slow_close):
    for count in range(30):
        async with Discord(latency=0.001 if count % 2 else 0) as discord:
            vc = await discord.a.connect(timeout=5)
            if slow_close:
                discord.closes_sockets = False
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


# --- oldpython ------------------------------------------------------------------


@pytest.mark.parametrize('force', [False, True])
@fake_clock
async def test_a_leave_that_is_not_confirmed_without_a_timeout(force):
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=None)
        discord.full = True
        discord.ops.clear()
        discord.link.end(1006)
        await soon(lambda: discord.ops == [None, A], 10)
        await quiet(discord)
        loop = asyncio.get_running_loop()
        start = loop.time()
        await asyncio.wait_for(vc.disconnect(force=force), 100)  # The bot isn't in voice, so Discord confirms nothing.
        assert 29 < loop.time() - start < 31
        await nothing_left(discord)


@pytest.mark.parametrize('timeout', [0.1, None])
@fake_clock
async def test_a_leave_that_is_not_confirmed(timeout):
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=timeout)
        discord.hold = True
        loop = asyncio.get_running_loop()
        started = loop.time()
        assert await outcome(asyncio.wait_for(vc.disconnect(), 100)) is None
        assert loop.time() - started < 31
        assert discord.registered is None


# --- clock ----------------------------------------------------------------------


@fake_clock
async def test_a_move_has_one_timeout():
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=0.5)
        discord.full = True
        moving = asyncio.ensure_future(outcome(vc.move_to(discord.b, timeout=0.2)))
        states = [ConnectionFlowState.got_voice_state_update, ConnectionFlowState.set_guild_voice_state]
        for i in range(10):  # What a reconnect that keeps failing does.
            await asyncio.sleep(0.1)
            vc._connection.state = states[i % 2]
        assert moving.done()


# --- late -----------------------------------------------------------------------


@fake_clock
async def test_the_old_socket_closes_slowly():
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=0.5)
        discord.closes_sockets = False
        discord.gates['close'].clear()
        server = discord.allocate()
        discord.queue([server, server])
        await soon(lambda: len(discord.links) >= 2 and vc.is_connected())
        discord.gates['close'].set()  # The old server answers the close.
        await asyncio.sleep(0.2)
        assert discord.served(vc)


# --- early ----------------------------------------------------------------------


@fake_clock
async def test_a_join_is_answered_before_it_is_sent():
    async with Discord() as discord:
        discord.gates['sent'].clear()
        joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=0.5)))
        await soon(lambda: discord.ops)
        await quiet(discord)
        discord.gates['sent'].set()
        assert await joining is None


@fake_clock
async def test_a_leave_is_answered_before_it_is_sent():
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=0.5)
        discord.ops.clear()
        discord.gates['sent'].clear()
        discord.link.end(1006)
        await soon(lambda: discord.ops == [None], 5)
        await quiet(discord)
        discord.gates['sent'].set()
        await asyncio.sleep(0.2)
        assert discord.registered is vc
        assert discord.served(vc)


# --- endpoint -------------------------------------------------------------------


@fake_clock
async def test_the_endpoint_comes_later():
    # The voice server changes. The first event has no endpoint, and the second has the one from before.
    async with Discord() as discord:
        discord.closes_sockets = False
        discord.gates['handshake'].clear()
        joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=5)))
        await soon(lambda: discord.links)
        await quiet(discord)
        server = discord.allocate()
        discord.queue([without_endpoint(server)])
        await quiet(discord)
        discord.queue([server])
        await soon(lambda: len(discord.links) == 2)
        discord.gates['handshake'].set()
        await soon(lambda: discord.served(discord.registered))
        await joining


# --- uncached -------------------------------------------------------------------


@pytest.mark.parametrize('who', ['moderator', 'program'])
@fake_clock
async def test_a_channel_that_is_not_cached(who):
    # As for a guild from Client.fetch_guild.
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        del discord.guild._channels[B]
        if who == 'moderator':
            discord.move(B)
            await quiet(discord)
        else:
            await vc.move_to(discord.b)
        await soon(lambda: discord.served(vc))
        assert vc.channel.id == B and vc.guild is discord.guild
        assert discord.a.id == A
        discord.link.end(1006)
        await soon(lambda: len(discord.links) == 3 and discord.served(vc), 5)
        await vc.disconnect()
        await nothing_left(discord)


@fake_clock
async def test_moving_to_a_channel_that_is_not_cached_between_two_joins():
    async with Discord() as discord:
        discord.plan.append(4006)
        joining = asyncio.ensure_future(discord.a.connect(timeout=30))
        await soon(lambda: discord.ops == [A, None])
        await quiet(discord)
        del discord.guild._channels[B]
        await discord.registered.move_to(discord.b, timeout=30)
        vc = await joining
        assert discord.served(vc) and discord.channel == B


@fake_clock
async def test_a_protocol_without_a_channel_is_unregistered():
    async with Discord() as discord:
        vc = await discord.a.connect(cls=Protocol)
        vc.channel = None  # What get_channel gives for one that isn't cached.
        vc.cleanup()
        assert discord.registered is None


# --- seqack ---------------------------------------------------------------------


@pytest.mark.parametrize('how', ['moves', 'reconnects'])
@fake_clock
async def test_a_new_voice_session_has_no_sequence_number(how):
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        await send_numbered(discord)
        assert vc._connection.ws.seq_ack == 1
        if how == 'moves':
            await vc.move_to(discord.b, timeout=5)
        else:
            discord.link.end(1006)
        await soon(lambda: len(discord.links) == 2 and discord.served(vc), 5)
        assert vc._connection.ws.seq_ack == -1


@pytest.mark.parametrize('resume', [False, True])
@fake_clock
async def test_heartbeats_acknowledge_messages_of_their_session(resume):
    async with Discord() as discord:
        connection = (await discord.a.connect(timeout=5))._connection
        await send_numbered(discord)

        async def acknowledged():
            await connection.ws.send_heartbeat(VoiceKeepAliveHandler(ws=connection.ws, interval=5).get_payload())
            return json.loads(discord.link.received[-1])['d']['seq_ack']

        assert await acknowledged() == 1
        await settle()  # Python 3.10 can lose a cancellation that comes together with a message.
        connection._runner.cancel()
        await settle()
        await connection.ws.close(4015)
        connection.ws = await connection._connect_websocket(resume)
        assert await acknowledged() == (1 if resume else -1)


async def send_numbered(discord):
    """The voice server sends an event with a sequence number."""
    discord.link.push(discord.rules.emit([Frame(CONNECT, {'user_ids': ['10']})]))
    await settle()


# --- Other orders and errors ----------------------------------------------------


@pytest.mark.parametrize('during', ['open', 'handshake'])
@fake_clock
async def test_a_kick_while_joining(during):
    async with Discord() as discord:
        discord.gates[during].clear()
        joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=30)))
        await soon(lambda: discord.ops)
        await quiet(discord)
        loop = asyncio.get_running_loop()
        started = loop.time()
        discord.kick()
        assert isinstance(await joining, ClientException)
        assert loop.time() - started < 0.1
        await nothing_left(discord)


@pytest.mark.skipif(sys.version_info >= (3, 12), reason='asyncio.wait_for is safe')
@fake_clock
async def test_a_cancelled_join_sends_nothing_after_the_leave():
    async with Discord(latency=0) as discord:
        for count in range(1, 13):
            joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=5)))
            await turns(count)
            await discord.registered.disconnect()
            await joining
            await nothing_left(discord)


@pytest.mark.parametrize('what', ['join', 'open', 'leave', 'close', 'stop'])
@pytest.mark.parametrize('error', [ConnectionResetError('down'), RuntimeError('bug')])
@fake_clock
async def test_errors(what, error):
    def fail(*_, **__):
        raise error

    async def fail_async(*_, **__):
        raise error

    async with Discord() as discord:
        if what in ('join', 'open'):
            target = (discord, 'voice_state') if what == 'join' else (discord.client.http, 'ws_connect')
            with patch.object(*target, fail_async):
                assert await outcome(discord.a.connect(timeout=0.5)) is error
            await nothing_left(discord)
            return

        vc = await discord.a.connect(timeout=0.3)
        if what == 'leave':
            discord.voice_state = fail_async
        elif what == 'close':
            link = discord.link

            async def fail_to_close(code):
                link.end(code)
                raise error

            link.close = fail_to_close
        else:
            vc._connection.voice_client = Wrapped(vc, fail)
        failure = await outcome(vc.disconnect())
        vc._connection.voice_client = vc
        assert failure is (error if what == 'stop' else None)
        assert discord.registered is None
        await soon(lambda: not readers() and not voice_tasks())


class Wrapped:
    """`vc`, but stop() raises when the connection calls it."""

    def __init__(self, vc, stop):
        self.vc, self.stop = vc, stop

    def __getattr__(self, name):
        return getattr(self.vc, name)


@pytest.mark.parametrize('method', ['stop', 'cleanup'])
@fake_clock
async def test_a_failing_subclass_does_not_hang_connect(method):
    def fail(self):
        getattr(VoiceClient, method)(self)
        raise RuntimeError('bug in a subclass')

    def create_connection_state(self):
        connections.append(VoiceConnectionState(self))
        return connections[-1]

    connections = []

    Client = type('Client', (VoiceClient,), {method: fail, 'create_connection_state': create_connection_state})

    async with Discord() as discord:
        discord.plan.append(4006)
        error = await outcome(asyncio.wait_for(discord.a.connect(cls=Client, reconnect=False), 2))
        assert isinstance(error, ConnectionClosed)
        assert discord.registered is None
        await settle()
        assert isinstance(connections[0]._connector.exception(), RuntimeError)  # asyncio logs it.


@fake_clock
async def test_a_client_that_gives_up_closes_its_websocket():
    async with Discord() as discord:
        discord.closes_sockets = False
        discord.gates['handshake'].clear()
        discord.gates['close'].clear()
        joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=0.2)))
        await soon(lambda: discord.links)
        close, finished = discord.link.close, []

        async def close_and_note(code):
            await close(code)
            finished.append(code)

        discord.link.close = close_and_note
        await soon(lambda: discord.ops == [A, None])
        await settle()
        discord.gates['close'].set()
        assert isinstance(await joining, asyncio.TimeoutError)
        await nothing_left(discord)
        assert finished


# --- Calls from events ----------------------------------------------------------


@fake_clock
async def test_calls_from_a_voice_state_event():
    async with Discord() as discord:
        results = []

        async def on_voice_state_update(member, before, after):
            if after.channel is None and before.channel is not None:
                results.append(await outcome(vc.disconnect()))
                results.append(await outcome(vc.move_to(discord.b)))
                results.append(await outcome(discord.b.connect(timeout=1)))

        vc = await discord.a.connect(timeout=0.5)
        discord.client.on_voice_state_update = on_voice_state_update
        discord.kick()
        await soon(lambda: len(results) == 3)
        assert results[0] is None and isinstance(results[1], ClientException) and results[2] is None
        assert discord.channel == B and discord.served(discord.registered)


@fake_clock
async def test_disconnect_from_after():
    """`after` runs in the player's thread, also when disconnect() stops the player."""

    class Player:
        def __init__(self, after):
            self.after = after

        def stop(self):
            threading.Thread(target=self.after).start()

    async with Discord(latency=0) as discord:  # The clock stands still while the thread may do something.
        vc = await discord.a.connect(timeout=0.5)
        loop = asyncio.get_running_loop()
        results = []

        def after():
            result = asyncio.run_coroutine_threadsafe(vc.disconnect(), loop).result(2)
            loop.call_soon_threadsafe(results.append, result)

        vc._player = Player(after)
        await vc.disconnect()
        with loop.external():
            await soon(lambda: results == [None])
        await nothing_left(discord)


@pytest.mark.parametrize('when', ['connecting', 'connected'])
@fake_clock
async def test_disconnect_from_the_websocket_hook(when):
    """Extensions give the voice websocket a hook, which the connector or the runner awaits."""
    unanswered = []

    class Client(VoiceClient):
        def create_connection_state(self):
            return VoiceConnectionState(self, hook=self.hook)

        async def hook(self, ws, message):
            if message['op'] == (CONNECT if when == 'connected' else HELLO):
                await self.disconnect()
                unanswered.append(len(discord.pending))

    async with Discord() as discord:
        error = await outcome(asyncio.wait_for(discord.a.connect(cls=Client, timeout=0.5), 2))
        if when == 'connected':
            assert error is None
            await send_numbered(discord)
        await nothing_left(discord)
        assert len(unanswered) == 1
        if when == 'connected':
            assert unanswered[0]  # The runner doesn't wait for Discord's answer.


# --- Other clients --------------------------------------------------------------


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


@fake_clock
async def test_a_custom_protocol():
    async with Discord() as discord:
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


@fake_clock
async def test_a_subclass_sees_every_call():
    async with Discord() as discord:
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


@pytest.fixture
def no_logs():
    # pytest keeps logged errors, and those refer to the client.
    logging.disable()
    yield
    logging.disable(logging.NOTSET)


@pytest.mark.parametrize('how', ['failed', 'moved'])
@fake_clock
async def test_an_ended_client_can_be_deleted(no_logs, how):
    async with Discord() as discord:
        if how == 'failed':
            discord.plan.append(4006)
        vc = None

        class Client(VoiceClient):
            def __init__(self, *args):
                nonlocal vc
                super().__init__(*args)
                vc = weakref.ref(self)

        error = await outcome(discord.a.connect(cls=Client, reconnect=False, timeout=1000))
        assert (error is not None) == (how == 'failed')
        del error
        if how == 'moved':
            await vc().move_to(discord.b, timeout=1000)
            assert not vc()._connection._state_waiters
            await vc().disconnect()
        await nothing_left(discord)
        discord.links.clear()
        discord.tasks.clear()
        discord.state = discord.bot._connection
        await asyncio.sleep(0.5)
        for thread in threading.enumerate():
            if isinstance(thread, (SocketReader, VoiceKeepAliveHandler)):
                thread.join(10)
        del thread
        gc.collect()
        assert vc() is None
