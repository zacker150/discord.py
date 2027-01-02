"""What a program sees of voice clients: connect, move_to, disconnect and Client.close, at once and cancelled anywhere.

Discord is `Call` of tests/fakes. The sections have the names of the bugs in specs/voice-client-api/README.md.
"""

import asyncio
import collections
import contextlib
import copy
import gc
import itertools
import json
import logging
import random
import socket
import sys
import threading
import weakref
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import urlsplit

import pytest
from aiohttp import WSMessage, WSMsgType

pytest.importorskip('nacl')
pytest.importorskip('davey')

from discord import ClientException, ConnectionClosed, VoiceClient, VoiceProtocol
from discord.backoff import ExponentialBackoff
from discord.gateway import DiscordVoiceWebSocket, VoiceKeepAliveHandler
from discord.voice_state import ConnectionFlowState, SocketReader, VoiceConnectionState
from fakes import payloads
from fakes.clock import fake_clock, settle, until
from fakes.voice import CONNECT, HELLO, SERVER, STATE, Call, Frame, Link, VoiceRules

A, B = 100, 101


class Discord(Call):
    """`Call` with a delay for its events, for any number of voice clients one after the other."""

    def __init__(self, latency=0.01):
        super().__init__(memory=True, wait_reader=False)
        self.latency = latency
        self.jitter = None  # A function: how much longer the next event takes. Each kind stays in order.
        self.ignores = False  # Discord ignores every join or move of the bot itself. Moderators can still move it.
        # The voice server hangs up when the bot leaves or is moved. Otherwise the library hears of that first.
        self.closes_sockets = True
        self.away = None  # What the gateway does with requests between two sessions: 'refuses' or 'swallows' them.
        self.refused = 0  # Requests.
        self.told = 0  # The voice server of the channel that the client was last told of.
        self._servers = []  # The same for the state events that are on their way.
        self._allocations = {}  # Of each voice server that Discord has named.
        self._due = collections.deque()
        self._last = {}
        update = self.place.update

        def update_place(data, **options):
            if not self.closes_sockets:
                self.place.link = None
            if 'requested' not in options:
                options['session'] = self.session_id
            if self.ignores and data['channel_id'] is not None and not options.get('move_members'):
                return []
            return update(data, **options)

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
        if self.away:
            return True  # It hasn't heard of the end of the session yet.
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

    async def voice_state(self, *args):
        if self.away == 'refuses':
            self.refused += 1
            raise ConnectionResetError('gateway unavailable')
        if self.away == 'swallows':
            await settle()  # The client notices only later.
        else:
            await super().voice_state(*args)

    def lose_session(self, *, away='refuses', knows=True):
        """The gateway session is over. If Discord doesn't know yet, it keeps the bot in voice."""
        self.pending.clear()  # The answers belong to that session.
        self._servers.clear()
        self.away, self.open = away, away == 'swallows'
        if knows:
            self.place.drop()

    def ready(self):
        """The client logs in again."""
        self.away, self.open = None, True
        self.session_id = f'after {self.session_id}'
        self.client._ready = asyncio.Event()  # As after start()
        guild = {'id': self.place.guild, 'unavailable': True}
        self.client._connection.parse_ready({'user': payloads.user(self.place.user), 'guilds': [guild]})

    def create(self, channels=(A, B)):
        """Discord sends the guild of the new session."""
        data = payloads.guild(
            self.place.guild,
            members=[payloads.member(self.place.user)],
            channels=[payloads.channel(id, type=2, bitrate=64000, user_limit=0) for id in channels],
        )
        voice_states = [self.place.state] if self.channel is not None else []
        self.client._connection.parse_guild_create({**data, 'unavailable': False, 'voice_states': voice_states})
        self.guild = self.client.get_guild(int(self.place.guild))
        self.a, self.b = self.guild.get_channel(A), self.guild.get_channel(B)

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


@pytest.fixture(autouse=True)
def stop_readers():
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
    """Socket readers that nobody has stopped. Those that were told to stop may need a moment of real time to end."""
    return [t for t in threading.enumerate() if isinstance(t, SocketReader) and not t._end.is_set()]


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
        discord.ignores = during == 'join'
        discord.gates[during].clear()
        joining = asyncio.ensure_future(discord.a.connect(timeout=5))
        await asyncio.sleep(0.2)
        loop = asyncio.get_running_loop()
        started = loop.time()
        joining.cancel()
        assert cancelled(await outcome(joining))
        assert loop.time() - started < 0.1
        discord.ignores = False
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


# --- rejoin ---------------------------------------------------------------------


@pytest.mark.parametrize('moves', ['one after the other', 'at once'])
@fake_clock
async def test_a_move_while_joining_sends_nothing(moves):
    async with Discord(latency=0.02) as discord:
        discord.gates['handshake'].clear()
        asyncio.ensure_future(outcome(discord.a.connect(timeout=5)))
        await soon(lambda: discord.links)
        discord.move(B)
        if moves == 'at once':
            discord.move(A)
        await asyncio.sleep(0.5)
        discord.gates['handshake'].set()
        await asyncio.sleep(0.5)
        assert discord.ops == [A]  # Discord has moved the bot already, so there's nothing to ask for.
        assert discord.served(discord.registered)


@fake_clock
async def test_a_new_server_before_the_state_event():
    async with Discord() as discord:
        discord.place.state_first = False
        discord.hold = True  # The test delivers the events.
        joining = asyncio.ensure_future(discord.a.connect(timeout=5))
        await soon(lambda: discord.pending)
        state = discord.pending.pop()
        discord.new_server()
        discord.pending.append(state)
        await discord.deliver(2)
        assert discord.links == []  # The voice server wants the session, which only the state event has.
        await discord.deliver()
        await joining
        assert len(discord.links) == 1 and discord.ops == [A]


@pytest.mark.parametrize('step', ['open', 'handshake'])
@pytest.mark.parametrize('count', [1, 3])
@fake_clock
async def test_a_new_server_while_joining(step, count):
    async with Discord() as discord:
        discord.gates[step].clear()
        joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=2)))
        await soon(lambda: discord.registered and discord.registered._connection.state.value > 3)
        await quiet(discord)
        for _ in range(count):  # The channel stays the same, so no state event comes.
            discord.new_server()
        await quiet(discord)
        discord.gates[step].set()
        assert await joining is None
        assert discord.served(discord.registered)
        assert discord.ops == [A]


# --- silent ---------------------------------------------------------------------


@fake_clock
async def test_a_move_that_times_out_raises():
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=0.5)
        discord.ignores = True
        assert isinstance(await outcome(vc.move_to(discord.b, timeout=0.05)), asyncio.TimeoutError)


# --- movestate ------------------------------------------------------------------


@fake_clock
async def test_a_cancelled_move_leaves_the_client_connected():
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=0.5)
        discord.ignores = True
        await outcome(asyncio.wait_for(vc.move_to(discord.b), 0.05))
        await asyncio.sleep(0.2)
        assert discord.served(vc)


@fake_clock
async def test_a_move_that_leaves_the_old_socket_open():
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=0.5)
        discord.closes_sockets = False
        await outcome(vc.move_to(discord.b, timeout=0.3))
        await asyncio.sleep(0.2)
        assert discord.served(vc)


@pytest.mark.parametrize('when', ['before the first join', 'between two joins'])
@fake_clock
async def test_move_while_no_join_is_out(when):
    async with Discord() as discord:
        if when == 'between two joins':
            discord.plan.append(4006)
        joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=4)))
        if when == 'between two joins':
            await soon(lambda: discord.ops == [A, None])
            await quiet(discord)
        else:
            await soon(lambda: discord.registered is not None)
            await asyncio.sleep(0.001)
        moving = asyncio.ensure_future(outcome(discord.registered.move_to(discord.b, timeout=4)))
        assert await joining is None
        assert await moving is None
        assert discord.served(discord.registered) and discord.channel == B


@fake_clock
async def test_cancel_move_anywhere():
    for count in range(30):
        async with Discord(latency=0) as discord:
            vc = await discord.a.connect(timeout=5)
            moving = asyncio.ensure_future(vc.move_to(discord.b))
            await turns(count)
            moving.cancel()
            await outcome(moving)
            await quiet(discord)
            await soon(lambda: discord.served(vc))
            await vc.move_to(discord.a)
            assert discord.channel == A and discord.served(vc)


# --- arrive ---------------------------------------------------------------------


@fake_clock
async def test_a_move_returns_in_the_new_channel():
    async with Discord(latency=0.05) as discord:
        vc = await discord.a.connect(timeout=0.5)
        discord.ignores = True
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
async def test_moving_to_a_channel_whose_server_is_still_to_come():
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        discord.new_server()
        await quiet(discord)
        await soon(lambda: discord.served(vc))
        await vc.move_to(discord.b, timeout=5)  # Finds out that the new server came without a move.
        discord.closes_sockets = False
        discord.move(A)  # By a moderator, as the next one.
        await quiet(discord)
        await soon(lambda: discord.served(vc))
        discord.hold = True
        discord.move(B)
        await discord.deliver()
        assert vc.channel.id == B and vc.is_connected()
        moving = asyncio.ensure_future(vc.move_to(discord.b, timeout=5))
        await settle()
        assert not moving.done()
        await discord.deliver(len(discord.pending))
        await moving
        assert discord.served(vc)


@fake_clock
async def test_moving_on_from_a_channel_whose_server_is_still_to_come():
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        discord.closes_sockets = False
        discord.hold = True
        discord.move(B)  # By a moderator.
        await discord.deliver()
        with patch.object(discord, 'voice_state', AsyncMock()) as request:
            moving = asyncio.ensure_future(vc.move_to(discord.a, timeout=5))
            await settle()
        await discord.deliver()  # The server for B lets the client in, because Discord hasn't got the request yet.
        await discord.voice_state(*request.await_args.args, **request.await_args.kwargs)
        await discord.deliver()  # The news of being in A.
        assert vc.is_connected() and vc.channel.id == A and not moving.done()
        await discord.deliver()
        await moving
        assert discord.served(vc)


@pytest.mark.parametrize('order', ['BA12', 'B1A2', '1B2A', '12BA', '1BA2', 'B12A'])
@fake_clock
async def test_two_moves_in_a_row(order):
    # Letters are state events, and digits server events.
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        discord.hold = True
        away = asyncio.ensure_future(outcome(vc.move_to(discord.b, timeout=5)))
        await settle()
        back = asyncio.ensure_future(outcome(vc.move_to(discord.a, timeout=5)))
        await settle()
        events = dict(zip('B1A2', discord.pending))
        for name in order:
            discord.arrive(events[name])
            await settle()
        # If it had to join again, those answers come last.
        discord.hold = False
        await discord.deliver(len(discord.pending))
        assert await back is None
        assert isinstance(await away, (type(None), asyncio.TimeoutError))
        await soon(lambda: discord.served(vc), 10)
        assert discord.channel == A
        # It knows where it stands, so the next move works as usual.
        await vc.move_to(discord.b, timeout=5)
        assert discord.served(vc) and discord.channel == B


@pytest.mark.parametrize('first', ['state', 'server'])
@pytest.mark.parametrize('client', ['joins', 'reconnects'])
@pytest.mark.parametrize('who', ['moderator', 'program'])
@pytest.mark.parametrize('at_once', [True, False])
@fake_clock
async def test_a_move_during_a_join(who, client, first, at_once):
    async with Discord() as discord:
        discord.place.state_first = first == 'state'
        joining = None
        if client == 'reconnects':
            await discord.a.connect(timeout=5)
        discord.gates['handshake'].clear()
        if client == 'reconnects':
            discord.link.end(1006)
            await soon(lambda: len(discord.links) == 2, 5)
        else:
            joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=5)))
            await soon(lambda: discord.links)
        await quiet(discord)
        vc, moving = discord.registered, None
        discord.ops.clear()
        discord.hold = True
        if who == 'moderator':
            discord.move(B)
        else:
            moving = asyncio.ensure_future(outcome(vc.move_to(discord.b, timeout=5)))
            await settle()
        if at_once:
            await discord.deliver(2)
        else:
            opened = len(discord.links)
            await discord.deliver()
            await asyncio.sleep(0.5)
            if first == 'state':
                assert len(discord.links) == opened  # The old server wouldn't let it in.
            await discord.deliver()
        discord.gates['handshake'].set()
        for call in (joining, moving):
            assert call is None or await call is None
        await soon(lambda: discord.served(vc))
        assert discord.ops == ([] if who == 'moderator' else [B])  # It never leaves.


@pytest.mark.parametrize('first', ['state', 'server'])
@fake_clock
async def test_a_move_in_the_middle_of_a_join(first):
    async with Discord() as discord:
        discord.place.state_first = first == 'state'
        discord.hold = True
        joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=5)))
        await soon(lambda: discord.pending)
        await discord.deliver()  # One of the two events of the join.
        moving = asyncio.ensure_future(outcome(discord.registered.move_to(discord.b, timeout=5)))
        await settle()
        discord.gates['handshake'].clear()
        for _ in range(3):
            await discord.deliver()
            await settle()
        discord.gates['handshake'].set()
        assert await moving is None and await joining is None
        assert discord.served(discord.registered) and discord.channel == B


@fake_clock
async def test_a_new_server_and_a_move_while_joining():
    # The server's event comes while the first websocket still closes. Only one connector may go on, with a socket.
    async with Discord() as discord:
        discord.place.state_first = False
        discord.closes_sockets = False
        discord.gates['handshake'].clear()
        joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=5)))
        await soon(lambda: discord.links)
        await quiet(discord)
        discord.gates['close'].clear()
        discord.move(B)
        await quiet(discord)
        discord.gates['handshake'].set()
        await soon(lambda: discord.served(discord.registered))
        discord.gates['close'].set()
        assert await joining is None
        await asyncio.sleep(10)
        assert discord.served(discord.registered)
        assert discord.ops == [A]


@pytest.mark.parametrize('client', ['connected', 'joining', 'moving'])
@fake_clock
async def test_a_voice_server_that_is_not_ready(client):
    # An event without an endpoint says that another one follows.
    async with Discord() as discord:
        discord.closes_sockets = False
        joining = moving = None
        if client == 'joining':
            discord.gates['handshake'].clear()
            joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=5, reconnect=False)))
            await soon(lambda: discord.links)
        else:
            vc = await discord.a.connect(timeout=5, reconnect=False)
        await quiet(discord)
        if client == 'moving':
            discord.hold = True
            moving = asyncio.ensure_future(vc.move_to(discord.b, timeout=5))
            await settle()
            state, server = discord.pending
            discord.arrive(state)
            discord.pending.clear()
            discord.hold = False
        else:
            server = discord.allocate()
        discord.queue([without_endpoint(server)])
        await quiet(discord)
        assert moving is None or not moving.done()
        discord.queue([server])  # The endpoint is the one from before.
        await quiet(discord)
        discord.gates['handshake'].set()
        for call in (joining, moving):
            assert call is None or await call is None
        await soon(lambda: discord.served(discord.registered))


@pytest.mark.parametrize('first', ['state', 'server'])
@fake_clock
async def test_a_move_during_a_join_to_the_same_voice_server(first):
    # Both events look like the ones from before, except for the channel.
    async with Discord() as discord:
        discord.place.state_first = first == 'state'
        discord.closes_sockets = False
        discord.gates['handshake'].clear()
        joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=5)))
        await soon(lambda: discord.links)
        await quiet(discord)
        state, (kind, data) = sorted(discord.place.join(B, move_members=True), key=lambda event: event[0] != STATE)
        discord.place.generation -= 1
        events = [state, (kind, {**data, 'token': discord.place.token})]
        discord.queue(events if first == 'state' else events[::-1])
        await quiet(discord)
        discord.gates['handshake'].set()
        assert await joining is None
        assert discord.served(discord.registered) and discord.ops == [A]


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


@fake_clock
async def test_a_wrong_timeout_ends_with_the_next_move():
    # A known limit. The client is on the new voice server before it hears of the new channel. When move_to() is called
    # then, it takes the server for one that came without a move, and waits for another.
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        discord.place.state_first = False
        discord.hold = True
        discord.move(B)
        server, state = discord.pending
        discord.hold = False
        discord.arrive(server)
        await soon(lambda: len(discord.links) == 2 and vc.is_connected())
        moving = asyncio.ensure_future(outcome(vc.move_to(discord.b, timeout=5)))
        await settle()
        discord.arrive(state)
        assert isinstance(await moving, asyncio.TimeoutError) and discord.served(vc)
        for target in (discord.a, discord.b, discord.b):
            await vc.move_to(target, timeout=5)
            assert discord.served(vc) and discord.channel == target.id


@fake_clock
async def test_a_wrong_timeout_ends_with_a_reconnect():
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        discord.place.state_first = False
        discord.hold = True
        discord.move(B)
        server, state = discord.pending
        discord.hold = False
        discord.arrive(server)
        await soon(lambda: len(discord.links) == 2 and vc.is_connected())
        moving = asyncio.ensure_future(outcome(vc.move_to(discord.b, timeout=5)))
        await settle()
        discord.arrive(state)
        assert isinstance(await moving, asyncio.TimeoutError)
        discord.link.end(1006)
        await soon(lambda: len(discord.links) == 3 and discord.served(vc), 5)
        await vc.move_to(discord.b, timeout=5)
        await moves_work(discord, vc)


# --- wiped ----------------------------------------------------------------------


async def moves_work(discord, vc):
    """`vc` is connected, and every kind of move does what it should."""
    assert discord.registered is vc and discord.served(vc)
    for state_first in (True, False):
        discord.place.state_first = state_first
        for target in (discord.b, discord.a, discord.a):
            assert await outcome(asyncio.wait_for(vc.move_to(target, timeout=None), 5)) is None
            assert discord.served(vc) and discord.channel == target.id
            await quiet(discord)
    # A moderator moves the bot, and its events come apart while the client reconnects.
    discord.gates['handshake'].clear()
    opened = len(discord.links)
    discord.link.end(1006)
    await soon(lambda: len(discord.links) > opened, 5)
    await quiet(discord)
    discord.hold = True
    discord.move(B)
    server, state = discord.pending
    discord.hold = False
    discord.arrive(server)
    await settle()
    discord.arrive(state)
    await settle()
    discord.gates['handshake'].set()
    await soon(lambda: discord.served(vc), 30)


@pytest.mark.parametrize('before', ['a reconnect', 'a cancelled connect'])
@pytest.mark.parametrize('order', ['leave state server', 'leave server state', 'server leave state'])
@fake_clock
async def test_a_server_event_passes_the_leave(before, order):
    async with Discord() as discord:
        if before == 'a reconnect':
            await discord.a.connect(timeout=5)
            discord.hold = True
            discord.link.end(1006)
            joining = None
        else:
            discord.gates['handshake'].clear()
            first = asyncio.ensure_future(outcome(discord.a.connect(timeout=5)))
            await soon(lambda: discord.links)
            await quiet(discord)
            discord.hold = True
            first.cancel()
            assert cancelled(await first)
            discord.gates['handshake'].set()
            joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=5)))
        await soon(lambda: len(discord.pending) == 3, 5)
        events = dict(zip(['leave', 'state', 'server'], discord.pending))
        discord.hold = False
        for name in order.split():
            discord.arrive(events[name])
            await settle()
        assert joining is None or await joining is None
        await soon(lambda: discord.served(discord.registered), 5)
        await moves_work(discord, discord.registered)


@pytest.mark.parametrize('order', ['leave state server', 'leave server state'])
@pytest.mark.parametrize('late', ['state', 'server'])
@fake_clock
async def test_a_move_that_the_join_passes(late, order):
    # A moderator moves the bot just before it reconnects. One event comes before the client asks, the other after.
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        discord.closes_sockets = False
        discord.hold = True
        discord.link.end(1006)
        await settle()
        discord.place.state_first = late == 'server'
        discord.move(B)
        early, other = discord.pending
        discord.place.state_first = True
        discord.arrive(early)
        await soon(lambda: len(discord.pending) == 4, 5)
        events = dict(zip(['leave', 'state', 'server'], discord.pending[1:]))
        discord.hold = False
        for event in [other, *(events[name] for name in order.split())]:
            discord.arrive(event)
            await settle()
        await soon(lambda: discord.served(vc), 30)
        await vc.move_to(discord.a, timeout=5)
        await moves_work(discord, vc)


@pytest.mark.parametrize('noted', [True, False])
@fake_clock
async def test_an_old_voice_server_change_is_forgotten(noted):
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        discord.new_server()
        await quiet(discord)
        if noted:
            await vc.move_to(discord.b, timeout=5)  # Knows of the change now.
        else:
            discord.move(B)
            await quiet(discord)
            await soon(lambda: discord.served(vc))
        discord.gates['handshake'].clear()
        discord.link.end(1006)
        await soon(lambda: len(discord.links) == 4, 5)
        await quiet(discord)
        discord.hold = True
        discord.move(A)
        state, server = discord.pending
        discord.hold = False
        discord.arrive(state)
        await settle()
        assert len(discord.links) == 4  # The new voice server is still to come.
        discord.arrive(server)
        discord.gates['handshake'].set()
        await soon(lambda: discord.served(vc))
        await vc.move_to(discord.a, timeout=5)  # Has nothing to wait for.
        await moves_work(discord, vc)


@fake_clock
async def test_a_leave_ends_the_wait_for_a_voice_server():
    # Discord has moved the bot, but has no voice server for it yet, and then the client reconnects.
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        discord.closes_sockets = False
        discord.hold = True
        discord.move(B)
        state, server = discord.pending
        discord.pending[1:] = [without_endpoint(server)]
        await discord.deliver(2)
        discord.hold = False
        discord.link.end(1006)
        await soon(lambda: len(discord.links) == 2 and discord.served(vc), 5)
        await vc.move_to(discord.b, timeout=5)  # Has nothing to wait for.
        await moves_work(discord, vc)


def test_voice_server_changes_add_up():
    from discord.voice_state import VoiceEvents

    events = VoiceEvents()
    events.add_channel(A)
    events.add_server()
    for stay in range(3):
        events.add_server()  # The voice server changes.
        events.note_server_changes()
        assert events.balance == events.server_changes == 1
        events.add_channel(B)
        events.ask_to_leave()
        events.ask_to_join()  # The client leaves and joins before the server of its last move has come.
        events.add_server()
        events.leave()
        assert events.balance == events.server_changes == 0
        events.add_channel(A)
        assert events.balance == -1
        events.add_server()


@pytest.mark.parametrize('changed', ['the first stay', 'the second stay'])
def test_every_leave_counts_voice_server_changes(changed):
    # move_to() never notes the change. The server of the last move in the second stay arrives late.
    from discord.voice_state import VoiceEvents

    events = VoiceEvents()
    events.add_channel(A)
    events.add_server()
    if changed == 'the first stay':
        events.add_server()
    events.ask_to_leave()
    events.ask_to_join()
    events.leave()
    events.add_channel(B)
    events.add_server()
    if changed == 'the first stay':
        events.ask_to_leave()
        events.ask_to_join()  # Before the client hears of the move.
        events.add_channel(A)
        events.add_server()
    else:
        events.add_server()
        events.ask_to_leave()
        events.ask_to_join()
        events.add_server()  # This one passes the leave.
        events.leave()
        assert events.balance == 1
        events.add_channel(A)
        assert events.balance == 0
        return
    events.leave()
    assert events.balance == 0
    events.add_channel(B)
    assert events.balance == -1
    events.add_server()
    assert events.balance == 0


@fake_clock
async def test_a_join_that_was_not_sent_does_not_count():
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        discord.new_server()
        await quiet(discord)
        await soon(lambda: discord.served(vc))
        discord.closes_sockets = False
        discord.hold = True
        discord.move(B)
        discord.arrive(discord.pending[0])
        voice_state = discord.voice_state
        failed = []

        async def fail_to_join(guild_id, channel_id, *args):
            if channel_id is not None:
                failed.append(channel_id)
                discord.voice_state = voice_state
                raise ConnectionResetError('down')
            await voice_state(guild_id, channel_id, *args)

        discord.voice_state = fail_to_join
        discord.link.end(1006)
        await soon(lambda: failed, 5)
        events = list(discord.pending)
        discord.hold = False
        for event in events:  # The server of the move, and the leave.
            discord.arrive(event)
        await soon(lambda: discord.served(vc), 10)
        await quiet(discord)
        assert vc._connection._events.balance == 0
        await vc.move_to(discord.a, timeout=5)
        assert discord.served(vc) and discord.channel == A


def test_two_leaves_without_a_join_between_them():
    from discord.voice_state import VoiceEvents

    events = VoiceEvents()
    events.add_channel(A)
    events.add_server()
    events.ask_to_leave()
    events.ask_to_leave()  # Discord confirms only one of them.
    events.ask_to_join()
    events.add_server()
    events.leave()
    assert events.balance == 1
    events.add_channel(A)
    assert events.balance == 0


@fake_clock
async def test_ignored_leaves_are_forgotten():
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=0.5)
        discord.ignores = True
        discord.link.end(1006)
        await soon(lambda: discord.ops.count(A) == 6, 1000)  # Discord confirms only the first leave.
        assert len(vc._connection._events.leaves) <= 1
        discord.ignores = False
        await soon(lambda: discord.served(vc), 1000)
        await vc.move_to(discord.b, timeout=5)
        assert discord.served(vc) and discord.channel == B


@fake_clock
async def test_a_reconnect_during_a_move_keeps_an_old_voice_server_change():
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        discord.new_server()
        await quiet(discord)
        discord.closes_sockets = False
        discord.gates['handshake'].clear()
        first = asyncio.ensure_future(outcome(vc.move_to(discord.b, timeout=60)))  # Notes the change.
        await soon(lambda: len(discord.links) == 3)
        discord.hold = True
        second = asyncio.ensure_future(outcome(vc.move_to(discord.a, timeout=60)))
        await soon(lambda: len(discord.pending) == 2)
        discord.arrive(discord.pending[0])
        await soon(lambda: len(discord.links) == 4)
        discord.link.end(4006)
        discord.gates['handshake'].set()
        # The server event of the second move arrives after the client has asked to join again.
        await soon(lambda: discord.ops[-2:] == [None, A], 10)
        events = list(discord.pending)
        discord.hold = False
        for event in events:
            discord.arrive(event)
        assert await second is None
        discord.hold = True
        discord.move(B)
        state, server = discord.pending
        discord.hold = False
        discord.arrive(state)
        await settle()
        assert not first.done()  # The new voice server is still to come.
        discord.arrive(server)
        assert await first is None
        assert discord.served(vc)
        await moves_work(discord, vc)


@fake_clock
async def test_a_join_after_a_confirmed_leave_starts_anew():
    async with Discord() as discord:
        discord.gates['handshake'].clear()
        discord.closes_sockets = False
        joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=30)))
        await soon(lambda: discord.links)
        discord.new_server()  # The voice server changes, and then the handshake fails.
        await soon(lambda: len(discord.links) == 2)
        discord.link.end(4006)
        discord.gates['handshake'].set()
        await soon(lambda: discord.channel is None)
        discord.gates['handshake'].clear()
        await soon(lambda: len(discord.links) == 3, 5)
        await quiet(discord)
        discord.hold = True
        discord.move(B)
        state, server = discord.pending
        discord.hold = False
        discord.arrive(state)
        await settle()
        assert len(discord.links) == 3  # The new voice server is still to come.
        discord.arrive(server)
        discord.gates['handshake'].set()
        assert await joining is None
        await moves_work(discord, discord.registered)


@fake_clock
async def test_the_first_join_forgets_an_earlier_client():
    async with Discord() as discord:
        discord.hold = True
        first = asyncio.ensure_future(outcome(discord.a.connect(timeout=5)))
        await soon(lambda: len(discord.pending) == 2)
        discord.arrive(discord.pending[0])
        await settle()
        first.cancel()
        assert cancelled(await first)
        server, leave = discord.pending
        discord.hold = False
        second = asyncio.ensure_future(outcome(discord.a.connect(timeout=5)))
        while discord.registered is None:
            await asyncio.sleep(0)
        await discord.registered._connection.voice_server_update(server[1])
        assert discord.ops == [A, None]  # It hasn't asked yet.
        discord.pending.remove(server)
        discord.arrive(leave)
        assert await second is None
        vc = discord.registered
        discord.hold = True
        moving = asyncio.ensure_future(outcome(vc.move_to(discord.b, timeout=5)))
        await settle()
        discord.arrive(discord.pending[0])
        back = asyncio.ensure_future(outcome(vc.move_to(discord.a, timeout=5)))
        await settle()
        assert not moving.done()  # The new voice server is still to come.
        for event in list(discord.pending):
            discord.arrive(event)
        discord.hold = False
        assert await back is None
        await moving
        await moves_work(discord, vc)


@pytest.mark.parametrize('changed', [False, True])
def test_the_count_is_right_in_every_order(changed):
    # `changed`: the voice server changes at the start, and move_to() notes it.
    # Three stays, and a move in the first two. Each kind of event stays in order. A server event can pass a leave, but
    # no leave passes a server event. The client asks for a new stay at any time after it has heard of the last one.
    from discord.voice_state import VoiceEvents

    states = [A, B, None, A, B, None, A]
    servers = [1, 1, 2, 2, 3]  # The stay that each belongs to.
    checked = 0
    for places in itertools.combinations(range(len(states) + len(servers)), len(servers)):
        order, left = [], iter(states)
        stays = iter(servers)
        for place in range(len(states) + len(servers)):
            order.append(('server', next(stays)) if place in places else ('state', next(left)))
        leaves = [i for i, event in enumerate(order) if event == ('state', None)]
        last = [max(i for i, event in enumerate(order) if event == ('server', stay)) for stay in (1, 2)]
        if last[0] > leaves[0] or last[1] > leaves[1]:
            continue
        if changed and order[2] == ('server', 1):
            continue
        if changed and set(order[:2]) != {('state', A), ('server', 1)}:
            continue
        firsts = [order.index(('server', stay)) for stay in (2, 3)]
        starts = [min(first, order.index(('state', A), leave)) for first, leave in zip(firsts, leaves)]
        for second, third in itertools.product(range(starts[0] + 1), range(starts[1] + 1)):
            if second > third or changed and second < 2:
                continue
            events = VoiceEvents()
            for i, (kind, value) in enumerate(order):
                if changed and i == 2:
                    events.add_server()
                    events.note_server_changes()
                for _ in range((second, third).count(i)):
                    events.ask_to_leave()
                    events.ask_to_join()
                if kind == 'server':
                    events.add_server()
                elif value is None:
                    events.leave()
                else:
                    events.add_channel(value)
            checked += 1
            assert events.balance == 0, (order, second, third)
    assert checked > 100


# --- older ----------------------------------------------------------------------


@pytest.mark.parametrize('target', ['the first channel', 'a third channel', 'the same channel'])
@fake_clock
async def test_an_older_move_does_not_override_a_newer_one(target):
    async with Discord(latency=0.05) as discord:
        third = copy.copy(discord.a)
        third.id = 102
        discord.guild._add_channel(third)
        channel = {'the first channel': discord.a, 'a third channel': third, 'the same channel': discord.b}[target]
        discord.gates['handshake'].clear()
        joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=30)))
        await soon(lambda: discord.links)
        discord.closes_sockets = False
        discord.move(B)
        discord.gates['handshake'].set()
        await soon(lambda: discord.ops == [A, None])
        vc = discord.registered
        await vc.move_to(channel, timeout=5)  # Newer than the event of the other move, which arrives after it.
        assert await joining is None
        assert discord.ops == [A, None, channel.id]
        assert discord.served(vc)


@fake_clock
async def test_an_old_request_does_not_hide_a_move():
    # move_to() chose the channel before the client left, so the other move is newer.
    async with Discord(latency=0.05) as discord:
        vc = await discord.a.connect(timeout=5)
        await vc.move_to(discord.b, timeout=5)
        await quiet(discord)
        discord.closes_sockets = False
        discord.gates['sent'].clear()
        discord.ops.clear()
        voice_state = discord.voice_state

        async def move_first(*args):  # Discord moves the bot just before it handles the leave.
            discord.voice_state = voice_state
            discord.move(A)
            await voice_state(*args)

        discord.voice_state = move_first
        discord.link.end(1006)
        await soon(lambda: discord.ops == [None], 5)
        await quiet(discord)
        discord.gates['sent'].set()
        await soon(lambda: discord.served(vc), 10)
        assert discord.ops == [None, A]


# --- pending --------------------------------------------------------------------


@fake_clock
async def test_moving_back_during_a_move():
    async with Discord(latency=0.05) as discord:
        vc = await discord.a.connect(timeout=0.5)
        first = asyncio.ensure_future(outcome(vc.move_to(discord.b)))
        await asyncio.sleep(0.01)
        await outcome(vc.move_to(discord.a, timeout=0.5))
        await asyncio.sleep(0.5)
        assert discord.channel == A
        first.cancel()


@pytest.mark.parametrize('moderator', [False, True])
@fake_clock
async def test_moving_back_while_older_events_arrive(moderator):
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        discord.closes_sockets = False
        discord.hold = True  # The test delivers the events.
        if moderator:
            discord.move(B)
            discord.move(A)
            targets = [discord.b]
        else:
            targets = [discord.b, discord.a, discord.b]
        moves = [asyncio.ensure_future(outcome(vc.move_to(channel, timeout=5))) for channel in targets]
        await settle()
        assert discord.channel == B
        discord.gates['open'].clear()
        await discord.deliver(3)  # In B, its server, and in A. The last move to B is still on its way.
        back = asyncio.ensure_future(vc.move_to(discord.a, timeout=5))
        await settle()
        assert not back.done()
        discord.gates['open'].set()
        discord.hold = False
        await discord.deliver(len(discord.pending))
        await back  # The websocket opened as the new token came, so it logged in with the last one.
        assert len(discord.place.violations) == 1
        discord.expected = discord.place.violations[:]
        await soon(lambda: discord.served(vc))
        assert discord.channel == A
        await asyncio.gather(*moves)


@pytest.mark.parametrize('how', ['fails', 'is held back'])
@fake_clock
async def test_moving_back_after_a_request_that_was_not_sent(how):
    async with Discord(latency=0.05) as discord:
        vc = await discord.a.connect(timeout=5)
        away = asyncio.ensure_future(outcome(vc.move_to(discord.b)))
        await settle()

        async def voice_state(*_, **__):
            if how == 'fails':
                raise ConnectionResetError('down')
            await asyncio.sleep(60)  # As the rate limiter does.

        with patch.object(discord, 'voice_state', voice_state):
            back = asyncio.ensure_future(outcome(vc.move_to(discord.a)))
            await settle()
            back.cancel()
            assert await back is not None

        await vc.move_to(discord.a, timeout=5)
        await soon(lambda: not discord.pending and discord.served(vc))
        assert discord.channel == A
        away.cancel()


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
        discord.ignores = True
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
        discord.ignores = True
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
        discord.ignores = True
        moving = asyncio.ensure_future(outcome(vc.move_to(discord.b, timeout=0.2)))
        states = [ConnectionFlowState.got_voice_state_update, ConnectionFlowState.set_guild_voice_state]
        for i in range(10):  # What a reconnect that keeps failing does.
            await asyncio.sleep(0.1)
            vc._connection.state = states[i % 2]
        assert moving.done()


# --- channel --------------------------------------------------------------------


@fake_clock
async def test_a_second_move_is_not_undone():
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=0.5)
        discord.gates['open'].clear()
        discord.move(B)
        await soon(lambda: vc._connection.state.name == 'got_voice_server_update')
        discord.ops.clear()
        discord.move(A)
        await asyncio.sleep(0.05)
        discord.gates['open'].set()
        await asyncio.sleep(0.3)
        assert B not in discord.ops
        assert discord.channel == A


@fake_clock
async def test_a_move_between_two_joins_is_not_undone():
    async with Discord(latency=0.05) as discord:
        discord.gates['handshake'].clear()
        joining = asyncio.ensure_future(discord.a.connect(timeout=30))
        await soon(lambda: discord.links)
        discord.closes_sockets = False
        discord.move(B)  # This makes the token invalid. The client hears of it only after it has left.
        discord.gates['handshake'].set()
        vc = await joining
        assert discord.ops == [A, None, B]
        assert discord.served(vc) and discord.channel == B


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


# --- codes ----------------------------------------------------------------------


FINAL = [4014, 4021, 4022]  # Discord's documentation says "Should not reconnect".


OTHERS = [1000, 1006, 4004, 4006, 4009, 4011, 4015, 4016, 4017, 4020, 4999]


@pytest.mark.parametrize('code', FINAL + OTHERS)
@fake_clock
async def test_refused_while_reconnecting(code):
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        await quiet(discord)
        discord.ops.clear()
        discord.closes_sockets = False
        discord.gates['handshake'].clear()
        discord.link.end(1006)
        await soon(lambda: len(discord.links) == 2, 5)
        moving = asyncio.ensure_future(outcome(vc.move_to(discord.a, timeout=None)))
        await quiet(discord)
        discord.plan.extend([code] * 5)
        discord.link.end(code)
        discord.gates['handshake'].set()
        if code in FINAL:
            assert isinstance(await moving, ClientException)
            assert discord.ops == [None, A, A, None]  # The second A is the move.
            await nothing_left(discord)
            discord.plan.clear()
            vc = await discord.a.connect(timeout=5)
        else:
            await soon(lambda: not discord.plan, 300)
            assert await moving is None
        assert discord.served(vc)


@pytest.mark.parametrize('reconnect', [True, False])
@pytest.mark.parametrize('code', FINAL + OTHERS)
@fake_clock
async def test_refused_while_joining(code, reconnect):
    async with Discord() as discord:
        discord.plan.append(code)
        discord.closes_sockets = False
        loop = asyncio.get_running_loop()
        started = loop.time()
        error = await outcome(discord.a.connect(timeout=5, reconnect=reconnect))
        if code in FINAL or not reconnect:
            assert isinstance(error, ConnectionClosed) and error.code == code
            assert loop.time() - started < 5.1
            assert discord.ops == [A, None]
            await nothing_left(discord)
            await discord.a.connect(timeout=5)
        else:
            assert error is None
        assert discord.served(discord.registered)


@pytest.mark.parametrize('code', FINAL + OTHERS)
@fake_clock
async def test_an_open_connection_is_closed(code):
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        await quiet(discord)
        discord.link.end(code)
        if code in FINAL or code == 1000:
            await soon(lambda: discord.registered is None, 10)
            assert discord.ops == [A, None]
            await nothing_left(discord)
            vc = await discord.a.connect(timeout=5)
        else:
            await soon(lambda: len(discord.links) == 2, 10)
            await soon(lambda: discord.served(vc))
        assert discord.served(vc)


@pytest.mark.parametrize('code', FINAL + OTHERS)
@fake_clock
async def test_refused_by_the_server_of_a_move(code):
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        await quiet(discord)
        discord.plan.append(code)
        discord.closes_sockets = False
        discord.ops.clear()
        moving = asyncio.ensure_future(outcome(vc.move_to(discord.b, timeout=60)))
        if code in FINAL:
            assert isinstance(await moving, ClientException)
            assert discord.ops == [B, None]
            await nothing_left(discord)
            vc = await discord.a.connect(timeout=5)
        else:
            assert await moving is None
        assert discord.served(vc)


@pytest.mark.parametrize('client', ['joins', 'reconnects', 'follows'])
@fake_clock
async def test_a_rate_limit_ends_the_connection_at_once(client):
    # After 4014 or 4022, the client waits for a move first.
    async with Discord() as discord:
        if client != 'joins':
            await discord.b.connect(timeout=30)
            await quiet(discord)
        discord.closes_sockets = False
        discord.plan.append(4021)
        loop = asyncio.get_running_loop()
        refused = loop.create_future()
        end = Link.end

        def note_and_end(self, code):
            if code == 4021:
                refused.set_result(loop.time())
            end(self, code)

        with patch.object(Link, 'end', note_and_end):
            if client == 'joins':
                error = await outcome(discord.a.connect(timeout=30))
                assert isinstance(error, ConnectionClosed) and error.code == 4021
            elif client == 'reconnects':
                discord.link.end(1006)
            else:
                discord.move(A)
            await soon(lambda: discord.registered is None, 100)
        assert loop.time() - await refused < 0.1
        await nothing_left(discord)


@pytest.mark.parametrize('code', [4014, 4022])
@pytest.mark.parametrize('first', ['state', 'server'])
@pytest.mark.parametrize('client', ['joins', 'joins once', 'reconnects', 'follows'])
@fake_clock
async def test_refused_because_of_a_move(client, first, code):
    # The voice server closes the websocket some time before the events of the move arrive.
    async with Discord() as discord:
        joining = None
        opened = 1
        if client.startswith('joins'):
            discord.gates['handshake'].clear()
            joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=5, reconnect=client == 'joins')))
        else:
            await discord.b.connect(timeout=5)
            await quiet(discord)
            discord.gates['handshake'].clear()
            if client == 'follows':
                discord.move(A)
            else:
                discord.ops.clear()
                discord.link.end(1006)
            opened = 2
        await soon(lambda: len(discord.links) == opened, 5)
        await quiet(discord)
        discord.ops.clear()
        discord.place.state_first = first == 'state'
        discord.closes_sockets = False
        discord.latency = 2
        discord.move(B if discord.channel == A else A)
        discord.link.end(code)
        discord.gates['handshake'].set()
        await asyncio.sleep(1)
        assert len(discord.links) == opened and discord.registered is not None
        assert joining is None or await joining is None
        await soon(lambda: discord.served(discord.registered), 5)
        assert discord.ops == []  # It never left.


@pytest.mark.parametrize('client', ['joins', 'is connected'])
@fake_clock
async def test_a_final_code_without_a_timeout(client):
    # It waits for a move for the usual 30 seconds.
    async with Discord() as discord:
        discord.closes_sockets = False
        if client == 'joins':
            discord.plan.append(4014)
            joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=None)))
            assert isinstance(await asyncio.wait_for(joining, 31), ConnectionClosed)
        else:
            await discord.a.connect(timeout=None)
            discord.link.end(4014)
            await soon(lambda: discord.registered is None, 31)
        await nothing_left(discord)


@fake_clock
async def test_a_late_refusal_does_not_extend_the_timeout():
    async with Discord() as discord:
        discord.closes_sockets = False
        discord.gates['handshake'].clear()
        loop = asyncio.get_running_loop()
        started = loop.time()
        joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=5)))
        await asyncio.sleep(3)
        discord.link.end(4014)
        error = await joining
        assert isinstance(error, ConnectionClosed) and error.code == 4014
        assert loop.time() - started < 5.1


@pytest.mark.parametrize('how', ['disconnect', 'kick', 'cancel'])
@fake_clock
async def test_ending_the_wait_for_a_move(how):
    async with Discord() as discord:
        discord.plan.append(4014)
        discord.closes_sockets = False
        joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=50)))
        await soon(lambda: discord.links and discord.links[-1].ended.is_set())
        await asyncio.sleep(1)
        assert not joining.done()
        if how == 'disconnect':
            await discord.registered.disconnect()
        elif how == 'kick':
            discord.kick()
        else:
            joining.cancel()
        error = await asyncio.wait_for(joining, 1)
        assert cancelled(error) if how == 'cancel' else isinstance(error, ClientException)
        await nothing_left(discord)
        await discord.a.connect(timeout=5)
        assert discord.served(discord.registered)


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


# --- overlap --------------------------------------------------------------------


@pytest.mark.parametrize('was', ['connected', 'joining', 'reconnecting'])
@fake_clock
async def test_closing_ends_a_call_whose_leave_waits_for_the_send_limit(was):
    """Otherwise its sockets and its threads would outlast Client.close() by up to a minute."""
    async with Discord() as discord:
        if was == 'joining':
            discord.gates['handshake'].clear()
            joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=90)))
            await soon(lambda: discord.links)
            vc = discord.registered
        else:
            vc = await discord.a.connect(timeout=90)
            if was == 'reconnecting':
                discord.gates['handshake'].clear()
                discord.link.end(4006)
                await soon(lambda: len(discord.links) == 2, 5)
        ended = []
        vc.stop = lambda: ended.append('player')
        discord.use_up_rate_limit()
        sent = len(discord.ops)
        leaving = asyncio.ensure_future(outcome(vc.disconnect()))
        await settle()
        assert not leaving.done() and readers()

        await discord.client.close()
        assert not leaving.done() and ended and not readers() and not voice_tasks()
        assert vc._connection.socket.fileno() == -1 and all(link.ended.is_set() for link in discord.links)
        assert discord.registered is None and len(discord.ops) == sent
        assert await leaving is None
        if was == 'joining':
            assert isinstance(await joining, ClientException)


@fake_clock
async def test_closing_ends_a_kicked_call_whose_voice_server_closes_slowly():
    async with Discord() as discord:
        discord.closes_sockets = False
        vc = await discord.a.connect(timeout=5)
        ended = []
        vc._player = Mock(stop=lambda: ended.append('player'))
        discord.gates['close'].clear()
        discord.kick()
        await soon(lambda: vc._connection._closed)
        await settle()
        assert readers()

        await discord.client.close()
        assert ended and not readers() and vc._connection.socket.fileno() == -1
        assert discord.registered is None
        discord.gates['close'].set()
        await settle()
        assert not voice_tasks()


@fake_clock
async def test_a_kick_ends_the_player():
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        ended = []
        vc._player = Mock(stop=lambda: ended.append('player'))
        discord.kick()
        await soon(lambda: discord.registered is None)
        assert ended == ['player']


# --- deadline -------------------------------------------------------------------


async def listen(discord, seconds):
    """Time passes in a call that works. After 30 seconds of silence, the client would reconnect."""
    for _ in range(seconds // 10):
        await send_numbered(discord)
        await asyncio.sleep(10)


@pytest.mark.parametrize('waits', [3, 60])
@fake_clock
async def test_a_move_keeps_its_timeout_while_it_waits_for_the_send_limit(waits):
    async with Discord() as discord:
        loop = asyncio.get_running_loop()
        vc = await discord.a.connect(timeout=5)
        discord.use_up_rate_limit(waits)
        discord.ignores = True  # So that Discord doesn't answer, if it gets the request at all.
        started, sent = loop.time(), len(discord.ops)
        assert isinstance(await outcome(vc.move_to(discord.b, timeout=5)), asyncio.TimeoutError)
        assert loop.time() - started == pytest.approx(5)
        discord.ignores = False
        await listen(discord, 120)
        # Nobody waits for that move any more, so a request that hasn't gone out never does.
        assert discord.ops[sent:] == ([B] if waits < 5 else []) and discord.served(vc) and vc.channel.id == A
        await works(discord, vc, A)


@pytest.mark.parametrize('timeout', [None, 90])
@fake_clock
async def test_a_move_with_enough_time_waits_for_the_send_limit(timeout):
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        discord.use_up_rate_limit()
        moving = asyncio.ensure_future(outcome(vc.move_to(discord.b, timeout=timeout)))
        await listen(discord, 50)
        assert not moving.done() and discord.ops == [A]
        await listen(discord, 20)
        assert moving.done() and await moving is None
        await works(discord, vc, B)


# --- unsent ---------------------------------------------------------------------


@pytest.mark.parametrize('end', ['times out', 'is cancelled', 'is disconnected', 'is disconnected at once'])
@fake_clock
async def test_a_join_that_was_never_sent_needs_no_leave(end):
    """The leave would have to wait for the send limit as well, and nothing would confirm it."""
    async with Discord() as discord:
        loop = asyncio.get_running_loop()
        if end != 'is disconnected at once':
            discord.use_up_rate_limit()
        started = loop.time()
        joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=5)))
        if end == 'is disconnected at once':
            await asyncio.sleep(0)  # It's registered, and its task hasn't started.
        else:
            await asyncio.sleep(1)
        if end == 'is cancelled':
            joining.cancel()
        elif end.startswith('is disconnected'):
            await discord.registered.disconnect()
        error = await joining
        expected = {'times out': asyncio.TimeoutError, 'is cancelled': asyncio.CancelledError}.get(end, ClientException)
        assert isinstance(error, expected)
        assert loop.time() - started == pytest.approx({'times out': 5, 'is disconnected at once': 0}.get(end, 1), abs=0.05)
        await nothing_left(discord)
        await asyncio.sleep(120)
        assert discord.ops == []
        assert discord.served(await discord.a.connect(timeout=5))


@pytest.mark.parametrize('end', ['times out', 'is cancelled', 'is disconnected'])
@fake_clock
async def test_a_join_that_is_being_sent_needs_a_leave(end):
    """Discord may have it already, although sending it hasn't returned yet."""
    async with Discord() as discord:
        discord.gates['sent'].clear()
        joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=5)))
        await soon(lambda: discord.ops == [A])
        vc = discord.registered
        if end == 'times out':
            await asyncio.sleep(5)
        elif end == 'is cancelled':
            joining.cancel()
        leaving = asyncio.ensure_future(vc.disconnect())
        await settle()
        discord.gates['sent'].set()
        assert await joining is not None
        await leaving
        assert discord.ops == [A, None]
        await nothing_left(discord)


@fake_clock
async def test_a_join_past_the_send_limit_needs_a_leave():
    """A program can replace what sends it, and then nothing tells the client when its turn has come."""
    async with Discord() as discord:
        discord._wait_to_send = AsyncMock(side_effect=lambda data: data)
        vc = await discord.a.connect(timeout=5)
        await vc.disconnect()
        assert discord.ops == [A, None]


@fake_clock
async def test_a_move_behind_a_join_that_was_never_sent_needs_a_leave():
    """Discord takes the move for a join if it gets nothing before it."""
    async with Discord() as discord:
        discord.use_up_rate_limit()
        joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=5)))
        await asyncio.sleep(1)
        moving = asyncio.ensure_future(outcome(discord.registered.move_to(discord.b, timeout=100)))
        assert isinstance(await joining, asyncio.TimeoutError) and isinstance(await moving, ClientException)
        await asyncio.sleep(120)
        assert discord.ops[-1:] in ([None], [])
        await nothing_left(discord)


# --- overtaken ------------------------------------------------------------------


@pytest.mark.parametrize('latency', [0.01, 0.3])
@fake_clock
async def test_a_move_while_a_reconnect_waits_in_line(latency):
    """The reconnect is first, and its leave and its join go out after the move."""
    async with Discord(latency=latency) as discord:
        vc = await discord.a.connect(timeout=5)
        discord.use_up_rate_limit(20)
        discord.link.end(4006)
        await asyncio.sleep(2)
        await vc.move_to(discord.b, timeout=30)
        assert discord.ops == [A, B, None, B]
        assert discord.served(vc) and vc.channel.id == discord.channel == B


def bar(discord, channel_id):
    """Discord ignores that the bot wants to go to this channel, as it does if the bot may not connect there. If the bot isn't
    in voice, it ignores that for a full channel too. Returns a function that ends this."""
    update, barred = discord.place.update, [True]

    def update_place(data, **options):
        if barred[0] and str(data['channel_id']) == str(channel_id) and not options.get('move_members'):
            return []
        return update(data, **options)

    discord.place.update = update_place
    return lambda: barred.__setitem__(0, False)


async def move_and_reconnect(discord, vc, channel, timeout, in_line):
    """The client leaves and joins right after the request of the move has gone out."""
    if in_line:
        discord.use_up_rate_limit(20)
        discord.link.end(4006)
        await asyncio.sleep(2)
    moving = asyncio.ensure_future(outcome(vc.move_to(channel, timeout=timeout)))
    if not in_line:
        await asyncio.sleep(0.1)
        discord.link.end(4006)
    return moving


@pytest.mark.parametrize('timeout', [None, 90, 10])
@pytest.mark.parametrize('in_line', [True, False])
@fake_clock
async def test_a_reconnect_goes_back_if_discord_ignores_the_move(in_line, timeout):
    """One join follows the move. The next one doesn't, although move_to() still waits."""
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        bar(discord, B)
        moving = await move_and_reconnect(discord, vc, discord.b, timeout, in_line)
        gives_up_in_line = in_line and timeout == 10
        # Our turn comes, the join times out, and there are two pauses before a reconnect.
        await soon(lambda: discord.served(vc), (18 if in_line else 0) + 5 + 10)
        assert vc.channel.id == discord.channel == A
        assert discord.ops == ([A, None, A] if gives_up_in_line else [A, B, None, B, None, A])
        if timeout is None:
            await quiet(discord)
            assert not moving.done()
            await vc.disconnect()
            assert isinstance(await moving, ClientException)
        else:
            assert isinstance(await moving, asyncio.TimeoutError)
            assert discord.served(vc) and vc.channel.id == discord.channel == A


@pytest.mark.parametrize('channel_id', [B, 102])
@fake_clock
async def test_a_reconnect_follows_the_next_move_again(channel_id):
    """Also if it has given up an earlier one, which still waits."""
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        admit = bar(discord, B)
        first = await move_and_reconnect(discord, vc, discord.b, None, False)
        await soon(lambda: discord.served(vc), 15)
        assert vc.channel.id == A and not first.done()
        admit()
        sent = len(discord.ops)
        channel = copy.copy(discord.b)
        channel.id = channel_id
        second = await move_and_reconnect(discord, vc, channel, 60, True)
        assert await second is None
        assert discord.ops[sent:] == [channel_id, None, channel_id]
        assert discord.served(vc) and vc.channel.id == discord.channel == channel_id
        await vc.disconnect()
        await first


@pytest.mark.parametrize('channel_id', [B, 102])
@fake_clock
async def test_a_reconnect_goes_back_if_discord_ignores_the_next_move_too(channel_id):
    """Each of the two calls that wait gets one join."""
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        bar(discord, B)
        bar(discord, channel_id)
        first = await move_and_reconnect(discord, vc, discord.b, None, False)
        await soon(lambda: discord.served(vc), 15)
        sent = len(discord.ops)
        channel = copy.copy(discord.b)
        channel.id = channel_id
        second = await move_and_reconnect(discord, vc, channel, None, False)
        await soon(lambda: discord.served(vc), 60)  # The pauses get longer.
        assert discord.ops[sent:] == [channel_id, None, channel_id, None, A]
        assert vc.channel.id == discord.channel == A
        assert not first.done() and not second.done()
        await vc.disconnect()
        await asyncio.gather(first, second)


@fake_clock
async def test_a_reconnect_goes_back_if_sending_the_join_takes_longer_than_the_timeout():
    """Discord has the join for the move, and ignores it. So it counts, although sending it hasn't returned."""
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        bar(discord, B)
        moving = await move_and_reconnect(discord, vc, discord.b, None, False)
        await soon(lambda: discord.ops == [A, B, None], 5)
        discord.gates['sent'].clear()
        await soon(lambda: discord.ops == [A, B, None, B], 5)
        await asyncio.sleep(6)
        discord.gates['sent'].set()
        await soon(lambda: discord.served(vc), 15)
        assert discord.ops == [A, B, None, B, None, A]
        assert vc.channel.id == discord.channel == A
        await vc.disconnect()
        await moving


@fake_clock
async def test_a_reconnect_keeps_the_move_if_the_voice_server_is_slow():
    """Discord has moved the bot, and only the voice server doesn't answer in time. Discord hasn't ignored the move."""
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        discord.gates['open'].clear()
        moving = await move_and_reconnect(discord, vc, discord.b, 90, True)
        await soon(lambda: discord.ops == [A, B, None, B, None], 40)  # The join has timed out.
        discord.gates['open'].set()
        assert await moving is None
        assert discord.ops == [A, B, None, B, None, B]
        assert discord.served(vc) and vc.channel.id == discord.channel == B


@fake_clock
async def test_a_reconnect_follows_the_move_again_if_its_join_was_never_sent():
    """Then Discord can't have ignored it."""
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        admit = bar(discord, B)
        send, failed = discord.voice_state, []

        async def fail_once(guild_id, channel_id, *args):
            if discord.ops[-1] is None and not failed:
                failed.append(channel_id)
                admit()
                raise ConnectionResetError('gateway unavailable')
            await send(guild_id, channel_id, *args)

        discord.voice_state = fail_once
        moving = await move_and_reconnect(discord, vc, discord.b, 60, False)
        assert await moving is None
        assert failed == [B] and discord.ops[-1] == B
        assert discord.served(vc) and vc.channel.id == discord.channel == B


# --- own ------------------------------------------------------------------------


async def move_while_out_of_voice(discord, vc, when, timeout, in_line):
    """A move to B that the next join has to do, because the client isn't in voice."""
    move = lambda: asyncio.ensure_future(outcome(vc.move_to(discord.b, timeout=timeout)))  # noqa: E731
    if when == 'a new login':
        moving = move()
        await asyncio.sleep(0)
        await end_session(discord)
        discord.ready()
        if in_line:
            discord.use_up_rate_limit(20)
        discord.create()
        return moving

    send, moves = discord.voice_state, []

    async def voice_state(guild_id, channel_id, *args):
        await send(guild_id, channel_id, *args)
        if channel_id is None and not moves:
            if in_line:
                discord.use_up_rate_limit(20)
            moves.append(move())
            await asyncio.sleep(0)

    discord.voice_state = voice_state
    discord.link.end(4006)
    await soon(lambda: moves, 5)
    return moves[0]


out_of_voice = pytest.mark.parametrize('when', ['a new login', 'between the leave and the join'])


@out_of_voice
@pytest.mark.parametrize('timeout', [None, 90, 10])
@pytest.mark.parametrize('in_line', [True, False])
@fake_clock
async def test_an_ignored_channel_never_becomes_our_own(when, timeout, in_line):
    """One join is for it. Then the client comes back to the channel that Discord has confirmed."""
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        bar(discord, B)
        sent = [A, B] if when == 'a new login' else [A, None]
        moving = await move_while_out_of_voice(discord, vc, when, timeout, in_line)
        assert vc.channel.id == A
        # Our turn comes, the join times out, and there is a pause before the next one.
        await soon(lambda: discord.served(vc), (20 if in_line else 0) + 5 + 5)
        assert vc.channel.id == discord.channel == A
        assert vc.channel is discord.a
        assert discord.ops == sent + ([A] if in_line and timeout == 10 else [B, None, A])
        if timeout is None:
            await quiet(discord)
            assert not moving.done()
        else:
            assert isinstance(await moving, asyncio.TimeoutError)
        # Nor does the move count later.
        await vc.disconnect()
        await moving
        assert discord.served(await discord.a.connect(timeout=5))


@out_of_voice
@pytest.mark.parametrize('timeout', [None, 90, 10])
@pytest.mark.parametrize('in_line', [True, False])
@fake_clock
async def test_a_move_while_out_of_voice_arrives(when, timeout, in_line):
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        discord.ignores = when == 'a new login'  # Otherwise it's there before the session ends.
        moving = await move_while_out_of_voice(discord, vc, when, timeout, in_line)
        discord.ignores = False
        gives_up = in_line and timeout == 10
        await soon(moving.done, 60)
        assert isinstance(moving.result(), asyncio.TimeoutError) if gives_up else moving.result() is None
        await soon(lambda: discord.served(vc), 15)
        assert vc.channel.id == discord.channel == (A if gives_up else B)
        assert discord.ops[2:] == [A if gives_up else B]


gives_up = pytest.mark.parametrize('end', ['times out', 'is cancelled'])


async def give_up(moving, end):
    if end == 'is cancelled':
        await asyncio.sleep(1)
        moving.cancel()
    assert isinstance(await moving, asyncio.TimeoutError if end == 'times out' else asyncio.CancelledError)


@out_of_voice
@gives_up
@fake_clock
async def test_a_move_that_has_given_up_is_withdrawn(when, end):
    """The program may do something else by now, so nothing is sent for it any more, though the client could enter."""
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        admit = bar(discord, B)
        moving = await move_while_out_of_voice(discord, vc, when, 3 if end == 'times out' else None, True)
        await give_up(moving, end)
        assert discord.ops == [A, B] if when == 'a new login' else [A, None]
        admit()
        await soon(lambda: discord.served(vc), 40)
        await quiet(discord)
        assert vc.channel.id == discord.channel == A
        assert discord.ops[2:] == [A]
        # Nothing of ours is on its way, so there's nothing to wait for.
        await vc.move_to(discord.a, timeout=5)
        assert discord.ops[2:] == [A]


@fake_clock
async def test_a_move_gives_up_before_the_first_join():
    """move_to() comes before the task of connect() has started, and the join has to wait for the send limit."""
    async with Discord() as discord:
        discord.use_up_rate_limit(3)
        joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=10)))
        await asyncio.sleep(0)
        vc = discord.registered
        # Not in a task of its own, which would start after that of connect().
        assert isinstance(await outcome(vc.move_to(discord.b, timeout=2)), asyncio.TimeoutError)
        assert discord.ops == []
        assert await joining is None
        await quiet(discord)
        assert discord.served(vc) and vc.channel.id == discord.channel == A
        assert discord.ops == [A]


@pytest.mark.parametrize('away', [False, True], ids=['', 'the gateway is away'])
@fake_clock
async def test_a_move_before_the_first_join_arrives(away):
    async with Discord() as discord:
        discord.away = 'refuses' if away else None
        discord.open = not away
        joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=10)))
        await asyncio.sleep(0)
        vc = discord.registered
        loop = asyncio.get_running_loop()
        started = loop.time()
        moved = await outcome(vc.move_to(discord.b, timeout=5))
        if away:  # connect() still fails at once.
            assert isinstance(moved, ClientException) and isinstance(await joining, ConnectionResetError)
            assert loop.time() - started < 1
            return
        assert moved is None and await joining is None
        assert discord.served(vc) and discord.channel == B and discord.ops == [B]


@pytest.mark.parametrize('state_first', [True, False])
@fake_clock
async def test_a_client_that_was_moved_during_the_handshake_has_nothing_to_send(state_first):
    """So it doesn't wait for the send limit either. That wait could be longer than the timeout."""
    async with Discord() as discord:
        discord.place.state_first = state_first
        discord.gates['handshake'].clear()
        joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=5)))
        await soon(lambda: discord.links)
        await quiet(discord)
        vc = discord.registered
        discord.hold = True
        moving = asyncio.ensure_future(outcome(vc.move_to(discord.b, timeout=5)))
        await settle()
        discord.use_up_rate_limit(20)
        await discord.deliver(2)
        discord.gates['handshake'].set()
        assert await joining is None and await moving is None
        assert discord.served(vc) and discord.channel == B and discord.ops == [A, B]


@pytest.mark.parametrize('first', [True, False], ids=['the first join', 'a reconnect'])
@fake_clock
async def test_a_move_gives_up_before_the_gateway_has_resumed(first):
    """The gateway is open again, but a request has to wait until Discord has resumed the session."""
    async with Discord() as discord:
        moves = []

        def resume_later():
            discord.use_up_rate_limit(4)
            discord._logged_in = False
            asyncio.get_running_loop().call_later(3, setattr, discord, '_logged_in', True)

        if first:
            resume_later()
            joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=10)))
            await asyncio.sleep(0)
            moved = await outcome(discord.registered.move_to(discord.b, timeout=1))
            assert await joining is None
        else:
            await discord.a.connect(timeout=10)
            send = discord.voice_state

            async def voice_state(guild_id, channel_id, *args):
                await send(guild_id, channel_id, *args)
                if channel_id is None and not moves:
                    moves.append(asyncio.ensure_future(outcome(discord.registered.move_to(discord.b, timeout=1))))
                    await asyncio.sleep(0)
                    resume_later()

            discord.voice_state = voice_state
            discord.link.end(4006)
            await soon(lambda: moves, 5)
            await soon(lambda: discord.served(discord.registered), 20)
            moved = await moves[0]
        assert isinstance(moved, asyncio.TimeoutError)
        assert discord.channel == A and B not in discord.ops


@pytest.mark.parametrize('channel', ['the own channel', 'another channel'])
@fake_clock
async def test_a_withdrawn_move_does_not_hide_a_move_by_a_moderator(channel):
    """The moderator moves the client just before it leaves to reconnect, and the events arrive after that."""
    async with Discord(latency=0.3) as discord:
        vc = await discord.a.connect(timeout=5)
        send, moves = discord.voice_state, []

        async def voice_state(guild_id, channel_id, *args):
            if channel_id is None and not moves:
                discord.move(102)
            await send(guild_id, channel_id, *args)
            if channel_id is None and not moves:
                discord.use_up_rate_limit(20)
                wanted = discord.a if channel == 'the own channel' else discord.b
                moves.append(asyncio.ensure_future(outcome(vc.move_to(wanted, timeout=0.1))))
                await asyncio.sleep(0)

        discord.voice_state = voice_state
        discord.link.end(4006)
        await soon(lambda: moves, 5)
        await soon(lambda: discord.served(vc), 40)
        assert isinstance(await moves[0], asyncio.TimeoutError)
        assert vc.channel.id == discord.channel == 102
        assert discord.ops == [A, None, 102]


@gives_up
@pytest.mark.parametrize('got', [True, False], ids=['Discord got the request', 'the request was lost'])
@fake_clock
async def test_a_move_that_gives_up_during_a_login_is_withdrawn(got, end):
    """It was sent, but the session that it was for has ended."""
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        if got:
            discord.ignores = True  # So that Discord doesn't answer before the session ends.
        else:
            discord.away = 'swallows'
        moving = asyncio.ensure_future(outcome(vc.move_to(discord.b, timeout=3 if end == 'times out' else None)))
        await asyncio.sleep(0)
        await end_session(discord)
        discord.ignores = False
        await give_up(moving, end)
        sent = len(discord.ops)
        await asyncio.sleep(5)
        discord.ready()
        discord.create()
        await soon(lambda: discord.served(vc), 10)
        await quiet(discord)
        assert vc.channel.id == discord.channel == A
        assert discord.ops[sent:] == [A]


@gives_up
@pytest.mark.parametrize('later', ['a reconnect', 'a new login'])
@fake_clock
async def test_a_move_that_discord_has_ignored_is_not_sent_later(later, end):
    """The client was connected all the time. It may enter when it joins again, but nobody waits for that any more."""
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        admit = bar(discord, B)
        moving = asyncio.ensure_future(outcome(vc.move_to(discord.b, timeout=3 if end == 'times out' else None)))
        await give_up(moving, end)
        assert discord.ops == [A, B]
        admit()
        if later == 'a reconnect':
            discord.link.end(4006)
            await soon(lambda: len(discord.ops) == 4, 10)
        else:
            await replace_session(discord)
            await soon(lambda: len(discord.ops) == 3, 10)
        await soon(lambda: discord.served(vc), 10)
        assert discord.ops[-1] == vc.channel.id == discord.channel == A


@out_of_voice
@pytest.mark.parametrize('older', [60, 3], ids=['waits', 'has given up'])
@fake_clock
async def test_a_newer_move_replaces_an_older_one(when, older):
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        bar(discord, B)
        third = copy.copy(discord.b)
        third.id = 102
        first = await move_while_out_of_voice(discord, vc, when, older, True)
        moving = asyncio.ensure_future(outcome(vc.move_to(third, timeout=60)))
        await soon(lambda: discord.served(vc), 40)
        assert vc.channel.id == discord.channel == 102
        assert discord.ops[2:] == [102]
        assert await moving is None and isinstance(await first, asyncio.TimeoutError)


@out_of_voice
@gives_up
@pytest.mark.parametrize('ignored', [False, True], ids=['allowed', 'ignored'])
@fake_clock
async def test_an_older_move_gets_its_turn_if_a_newer_one_has_given_up(when, end, ignored):
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        admit = bar(discord, B)
        older = await move_while_out_of_voice(discord, vc, when, 60, True)
        third = copy.copy(discord.b)
        third.id = 102
        await give_up(asyncio.ensure_future(outcome(vc.move_to(third, timeout=3 if end == 'times out' else None))), end)
        if not ignored:
            admit()
        await soon(lambda: discord.served(vc), 40)
        assert vc.channel.id == discord.channel == (A if ignored else B)
        assert discord.ops[2:] == ([B, None, A] if ignored else [B])
        assert isinstance(await older, asyncio.TimeoutError) if ignored else await older is None


@out_of_voice
@fake_clock
async def test_a_newer_move_while_the_join_for_an_older_one_waits_to_be_sent(when):
    """That join never goes out. The newer request does."""
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        send, free, waiting = discord.voice_state, asyncio.Event(), []

        async def voice_state(guild_id, channel_id, *args):
            if channel_id == B:
                waiting.append(channel_id)
                await free.wait()
            await send(guild_id, channel_id, *args)

        discord.ignores = when == 'a new login'  # Otherwise it's there before the session ends.
        first = await move_while_out_of_voice(discord, vc, when, 60, False)
        discord.voice_state, discord.ignores = voice_state, False
        await soon(lambda: waiting == [B], 5)
        assert vc._connection.state is ConnectionFlowState.set_guild_voice_state
        third = copy.copy(discord.b)
        third.id = 102
        moving = asyncio.ensure_future(outcome(vc.move_to(third, timeout=30)))
        await asyncio.sleep(6)
        free.set()
        await soon(lambda: discord.served(vc), 20)
        assert vc.channel.id == discord.channel == 102
        assert await moving is None and isinstance(await first, asyncio.TimeoutError)
        # Nothing is left for a later join.
        discord.link.end(4006)
        await soon(lambda: discord.ops[-2:] == [None, 102], 10)


@fake_clock
async def test_a_new_login_tries_a_waiting_move_again():
    """Discord has ignored it, and a reconnect has given it up. The client may be able to enter by now."""
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        admit = bar(discord, B)
        moving = await move_and_reconnect(discord, vc, discord.b, None, False)
        await soon(lambda: discord.served(vc), 15)
        assert vc.channel.id == A and not moving.done()
        admit()
        await replace_session(discord)
        await soon(moving.done, 60)
        assert moving.result() is None
        assert discord.served(vc) and vc.channel.id == discord.channel == B


@fake_clock
async def test_a_newer_move_that_discord_has_got_is_not_sent_again():
    """The join for an older one runs out of time before it is sent. The newer request goes out, but nobody waits for it."""
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        send, given_up = discord.voice_state, asyncio.Event()

        async def voice_state(guild_id, channel_id, *args):
            if channel_id == B:
                try:
                    await asyncio.Event().wait()
                finally:
                    given_up.set()
            if channel_id == 102:
                await given_up.wait()
            await send(guild_id, channel_id, *args)

        admit = bar(discord, 102)
        first = await move_while_out_of_voice(discord, vc, 'between the leave and the join', 60, False)
        discord.voice_state = voice_state
        await soon(lambda: vc._connection.state is ConnectionFlowState.set_guild_voice_state, 5)
        third = copy.copy(discord.b)
        third.id = 102
        moving = asyncio.ensure_future(outcome(vc.move_to(third, timeout=None)))
        await given_up.wait()
        await asyncio.sleep(0.001)
        assert discord.ops == [A, None, 102]
        for call in (first, moving):
            call.cancel()
            await call
        admit()
        await soon(lambda: discord.served(vc), 20)
        assert discord.ops == [A, None, 102, None, A]
        assert vc.channel.id == discord.channel == A


@pytest.mark.parametrize('gone', ['the old channel', 'the new channel', 'both'])
@fake_clock
async def test_a_channel_is_gone_after_a_new_login_during_a_move(gone):
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        discord.ignores = True
        moving = asyncio.ensure_future(outcome(vc.move_to(discord.b, timeout=60)))
        await asyncio.sleep(0)
        await end_session(discord)
        discord.ready()
        discord.ignores = gone == 'the new channel'
        discord.create(channels={'the old channel': [B], 'the new channel': [A], 'both': [102]}[gone])
        if gone == 'both':
            assert isinstance(await moving, ClientException)
            await nothing_left(discord)
            return
        if gone == 'the old channel':
            await soon(moving.done, 30)
            assert moving.result() is None
        else:
            await asyncio.sleep(8)
            discord.ignores = False
        await soon(lambda: discord.served(vc), 15)
        assert vc.channel.id == discord.channel == (B if gone == 'the old channel' else A)
        await vc.disconnect()
        await moving


@fake_clock
async def test_the_old_channel_is_gone_after_a_move_has_given_up():
    """The move is withdrawn, so there is no channel left to join."""
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        discord.ignores = True
        moving = asyncio.ensure_future(outcome(vc.move_to(discord.b, timeout=2)))
        await asyncio.sleep(0)
        await end_session(discord)
        discord.ready()
        assert isinstance(await moving, asyncio.TimeoutError)
        discord.ignores = False
        sent = len(discord.ops)
        discord.create(channels=[B])
        await soon(lambda: discord.registered is None, 15)
        await quiet(discord)
        assert vc._connection._closed and len(discord.ops) == sent


@gives_up
@pytest.mark.parametrize('older', [False, True], ids=['', 'an older call waits'])
@fake_clock
async def test_the_old_channel_is_gone_and_a_move_gives_up_before_the_join(end, older):
    """As above, but the guild has arrived already, and the join waits for the send limit."""
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        third = copy.copy(discord.b)
        third.id = 102
        discord.ignores = True
        calls = [asyncio.ensure_future(outcome(vc.move_to(third, timeout=60)))] if older else []
        await settle()
        moving = asyncio.ensure_future(outcome(vc.move_to(discord.b, timeout=3 if end == 'times out' else None)))
        await asyncio.sleep(0)
        await end_session(discord)
        discord.ready()
        discord.ignores = False
        sent = len(discord.ops)
        discord.use_up_rate_limit(20)
        discord.create(channels=[B, 102])
        await settle()
        assert vc.channel.id == A and vc.guild is discord.guild
        await give_up(moving, end)
        if older:
            await soon(lambda: discord.served(vc), 40)
            assert vc.channel is discord.guild.get_channel(102) and discord.ops[sent:] == [102]
            assert await calls[0] is None
            return
        await soon(lambda: discord.registered is None, 40)
        await quiet(discord)
        assert vc._connection._closed and len(discord.ops) == sent


@fake_clock
async def test_the_old_channel_is_gone_and_so_is_that_of_the_latest_move():
    """Then the one before counts."""
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        third = copy.copy(discord.b)
        third.id = 102
        discord.ignores = True
        moves = [asyncio.ensure_future(outcome(vc.move_to(channel, timeout=60))) for channel in (discord.b, third)]
        await settle()
        await end_session(discord)
        discord.ready()
        discord.ignores = False
        sent = len(discord.ops)
        discord.create(channels=[B])
        await soon(moves[0].done, 20)
        assert moves[0].result() is None and discord.served(vc) and discord.channel == B
        assert discord.ops[sent:] == [B] and not moves[1].done()
        await vc.disconnect()
        await moves[1]


@fake_clock
async def test_the_old_channel_is_gone_at_the_send_limit():
    """There is nothing to send, so the call ends at once."""
    async with Discord() as discord:
        await discord.a.connect(timeout=5)
        await end_session(discord)
        discord.ready()
        discord.use_up_rate_limit()
        discord.create(channels=[B])
        await soon(lambda: discord.registered is None, 1)
        assert discord.ops == [A]


@pytest.mark.parametrize('logins', [1, 2])
@fake_clock
async def test_the_old_channel_is_gone_and_the_guild_becomes_unavailable(logins):
    """Before the client has looked at the new guild. It still knows then that there is no channel to join."""
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        discord.ignores = True
        moving = asyncio.ensure_future(outcome(vc.move_to(discord.b, timeout=4)))
        await asyncio.sleep(0)
        for _ in range(logins):
            await settle()
            await end_session(discord)
            discord.ready()
            discord.use_up_rate_limit(10)
            discord.create(channels=[B])
        discord.client._connection.parse_guild_delete({'id': discord.place.guild, 'unavailable': True})
        await asyncio.sleep(1)
        discord.create(channels=[B])
        assert isinstance(await moving, asyncio.TimeoutError)
        await soon(lambda: discord.registered is None, 20)
        assert A not in discord.ops[1:]
        await nothing_left(discord)


@fake_clock
async def test_the_old_channel_is_gone_in_one_session_only():
    """The bot may not have been allowed to see it for a while. The client comes back to it."""
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        discord.ignores = True
        moving = asyncio.ensure_future(outcome(vc.move_to(discord.b, timeout=4)))
        await asyncio.sleep(0)
        for channels in ([B], [A, B]):
            await settle()
            await end_session(discord)
            discord.ready()
            discord.use_up_rate_limit(10)
            discord.create(channels=channels)
        assert isinstance(await moving, asyncio.TimeoutError)
        discord.ignores = False
        await soon(lambda: discord.served(vc), 20)
        assert discord.ops == [A, B, A]
        assert vc.channel is discord.a and discord.channel == A


@fake_clock
async def test_the_old_channel_is_gone_while_connect_waits():
    """It ends as soon as the move has given up, not only after its timeout."""
    async with Discord() as discord:
        discord.ignores = True
        joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=60)))
        await asyncio.sleep(1)
        await end_session(discord)
        moving = asyncio.ensure_future(outcome(discord.registered.move_to(discord.b, timeout=5)))
        discord.ready()
        sent = len(discord.ops)
        discord.use_up_rate_limit(10)
        discord.create(channels=[B])
        await soon(joining.done, 15)
        assert isinstance(joining.result(), ClientException) and isinstance(await moving, asyncio.TimeoutError)
        assert len(discord.ops) == sent
        await nothing_left(discord)


def fetch_from(discord):
    """Client.fetch_channel finds every channel. It doesn't put them into the cache."""

    async def get_channel(channel_id):
        return payloads.channel(channel_id, guild_id=discord.place.guild, type=2, bitrate=64000, user_limit=0)

    discord.client.http.get_channel = get_channel


@pytest.mark.parametrize('outage', [False, True], ids=['', 'the guild is unavailable'])
@fake_clock
async def test_a_reconnect_to_a_channel_whose_event_is_late(outage):
    """A channel that isn't in the cache can be new. That doesn't mean that it was deleted."""
    async with Discord() as discord:
        discord.create(channels=[A])
        fetch_from(discord)
        if outage:
            discord.client._connection.parse_guild_delete({'id': discord.place.guild, 'unavailable': True})
        channel = await discord.client.fetch_channel(B)
        vc = await channel.connect(timeout=5)
        assert discord.guild.get_channel(B) is None
        discord.link.end(4006)
        await soon(lambda: discord.ops == [B, None, B] and discord.served(vc), 5)
        assert vc.channel.id == discord.channel == B


@pytest.mark.parametrize('when', ['a new login', 'the bot has left the guild and come back'])
@fake_clock
async def test_a_reconnect_with_a_channel_from_an_old_guild(when):
    """The program has kept the channel. The old guild doesn't know the channels that came later."""
    async with Discord() as discord:
        discord.create(channels=[A])
        kept = discord.guild.get_channel(A)
        if when == 'a new login':
            discord.ready()
        else:
            discord.client._connection.parse_guild_delete({'id': discord.place.guild})
        discord.create(channels=[A, B])
        vc = await kept.connect(timeout=5)
        await vc.move_to(discord.guild.get_channel(B), timeout=5)
        assert vc.guild is not discord.guild and vc.guild.get_channel(B) is None
        discord.link.end(4006)
        await soon(lambda: discord.ops == [A, B, None, B] and discord.served(vc), 5)
        assert vc.channel.id == discord.channel == B


@pytest.mark.parametrize('first', [True, False], ids=['the first join', 'after a refused handshake'])
@fake_clock
async def test_a_move_to_a_channel_whose_event_is_late(first):
    """The same for the channel of a move_to() that comes before the next join."""
    async with Discord() as discord:
        discord.create(channels=[] if first else [A])
        fetch_from(discord)
        a, b = [await discord.client.fetch_channel(channel_id) for channel_id in (A, B)]
        if not first:
            discord.plan.append(4006)
        joining = asyncio.ensure_future(outcome(a.connect(timeout=8)))
        await asyncio.sleep(0)
        if not first:
            await soon(lambda: discord.ops == [A, None])
            await quiet(discord)
            discord.client._connection.parse_channel_delete({'id': str(A), 'guild_id': discord.place.guild})
            bar(discord, A)
        assert await outcome(discord.registered.move_to(b, timeout=4)) is None
        assert await joining is None and discord.channel == B


@pytest.mark.parametrize('end', ['the client may enter', 'the move gives up'])
@fake_clock
async def test_the_old_channel_is_gone_and_the_new_one_is_ignored(end):
    """There is no channel to come back to, so the client tries the new one as long as the move waits."""
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        admit = bar(discord, B)
        moving = asyncio.ensure_future(outcome(vc.move_to(discord.b, timeout=60)))
        await asyncio.sleep(0)
        await end_session(discord)
        discord.ready()
        sent = len(discord.ops)
        discord.create(channels=[B, 102])
        await soon(lambda: discord.ops[sent:].count(B) == 2, 30)
        assert vc.channel.id == A
        if end == 'the client may enter':
            admit()
            await soon(moving.done, 60)
            assert moving.result() is None and discord.served(vc) and vc.channel.id == B
            # That's our own channel now, and the next move that Discord ignores ends there.
            third = copy.copy(discord.b)
            third.id = 102
            bar(discord, 102)
            moving = await move_and_reconnect(discord, vc, third, None, False)
            await soon(lambda: discord.served(vc), 15)
            assert vc.channel.id == discord.channel == B
            await vc.disconnect()
            await moving
            return
        assert isinstance(await moving, asyncio.TimeoutError)
        await soon(lambda: discord.registered is None, 200)  # The pauses between two joins get longer.
        admit()
        await nothing_left(discord)


# --- surviving ------------------------------------------------------------------


@fake_clock
async def test_every_order_of_moves_before_a_new_session():
    """As `Wanted` in the model: the call goes to the channel of the latest move() that still waits, if there is one."""
    C = 102
    moves = list(itertools.product([B, C], ['waits', 'times out', 'is cancelled']))
    for plan in itertools.chain.from_iterable(itertools.product(moves, repeat=count) for count in (1, 2, 3)):
        async with Discord() as discord:
            vc = await discord.a.connect(timeout=5)
            channels = {B: discord.b, C: copy.copy(discord.b)}
            channels[C].id = C
            discord.ignores = True
            calls = []
            for channel_id, end in plan:
                timeout = 1 if end == 'times out' else None
                calls.append(asyncio.ensure_future(outcome(vc.move_to(channels[channel_id], timeout=timeout))))
                await settle()
            for call, (_, end) in zip(calls, plan):
                if end == 'is cancelled':
                    call.cancel()
            await asyncio.sleep(2)
            discord.ignores = False
            await end_session(discord, 'refuses', True, 0)
            discord.ready()
            discord.create(channels=(A, B, C))
            await soon(lambda: discord.served(vc), 10)
            waiting = [(call, channel_id) for call, (channel_id, end) in zip(calls, plan) if end == 'waits']
            assert vc.channel.id == (waiting[-1][1] if waiting else A), plan
            for call, channel_id in waiting:
                if channel_id == vc.channel.id:
                    assert await call is None, plan
            await vc.disconnect()
            await asyncio.gather(*calls)


@pytest.mark.parametrize('arrives', ['moves there', 'is there already'])
@fake_clock
async def test_a_move_that_is_done_outlasts_an_earlier_one_that_waits(arrives):
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        discord.ignores = True
        other = copy.copy(discord.b)
        other.id = 102
        first = asyncio.ensure_future(outcome(vc.move_to(other, timeout=None)))
        await quiet(discord)
        discord.ignores = False
        if arrives == 'moves there':
            await vc.move_to(discord.b, timeout=5)
        else:
            # It joins again where the first one wants to go, but somebody moves it back before it's connected.
            discord.gates['open'].clear()
            discord.link.end(4006)
            await soon(lambda: discord.channel == 102, 10)
            discord.move(A)
            discord.gates['open'].set()
            await soon(lambda: discord.served(vc), 10)
            sent = len(discord.ops)
            await vc.move_to(discord.a, timeout=5)
            assert len(discord.ops) == sent
        wanted = vc.channel.id
        assert not first.done()
        await end_session(discord, 'refuses', True, 0)
        discord.ready()
        discord.create(channels=(A, B, 102))
        await soon(lambda: discord.served(vc), 10)
        assert vc.channel.id == wanted == (B if arrives == 'moves there' else A)
        await vc.disconnect()
        assert isinstance(await first, ClientException)


# --- opening --------------------------------------------------------------------


@pytest.mark.parametrize('comes_back', ['that server', 'another one'])
@fake_clock
async def test_a_move_to_a_voice_server_that_does_not_open_the_websocket(comes_back):
    """The timeout for connecting covers all of it, as in a join. aiohttp alone would wait for five minutes."""
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        discord.gates['open'].clear()
        discord.move(B)
        await quiet(discord)
        await asyncio.sleep(4)
        assert discord.ops == [A]
        if comes_back == 'that server':
            discord.gates['open'].set()
            await soon(lambda: discord.served(vc), 0.5)
            assert discord.ops == [A]
        else:
            await soon(lambda: discord.ops == [A, None, B], 3)
            discord.gates['open'].set()
        await works(discord, vc, B)


# --- blocking -------------------------------------------------------------------


@fake_clock
async def test_the_reader_only_gets_sockets_that_do_not_block(monkeypatch):
    """It may be just about to read from the previous one, and reads from whichever is there. A new one has no packets yet."""
    timeouts = []

    def publish(connection, sock):
        connection.__dict__['socket'] = sock
        if sock:
            timeouts.append(sock.gettimeout())

    monkeypatch.setattr(
        VoiceConnectionState, 'socket', property(lambda self: self.__dict__['socket'], publish), raising=False
    )
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        await vc.move_to(discord.b, timeout=5)
        discord.link.end(4006)
        await soon(lambda: len(discord.links) == 3 and discord.served(vc), 5)
    assert len(timeouts) >= 2 and set(timeouts) == {0.0}


# --- Other orders and errors ----------------------------------------------------


@pytest.mark.parametrize('closes', [True, False])
@pytest.mark.parametrize('latency', [0, 0.02])
@fake_clock
async def test_the_server_event_comes_first(closes, latency):
    async with Discord(latency=latency) as discord:
        discord.place.state_first = False
        discord.closes_sockets = closes
        vc = await discord.a.connect(timeout=1)
        for channel in (discord.b, discord.a):
            await vc.move_to(channel, timeout=1)
            await quiet(discord)
            await soon(lambda: discord.served(vc))
        discord.move(B)
        await quiet(discord)
        await soon(lambda: discord.served(vc) and discord.channel == B)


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


@fake_clock
async def test_a_cancellation_is_not_lost_as_a_message_arrives():
    """asyncio.wait_for() returned the message instead, before Python 3.12."""
    running = []
    for count in range(6):
        arriving = asyncio.get_running_loop().create_future()

        async def receive():
            return await arriving

        ws = DiscordVoiceWebSocket(Mock(receive=receive), asyncio.get_running_loop())
        ws.received_message = AsyncMock()
        polling = asyncio.ensure_future(ws.poll_event())
        await turns(3)
        arriving.set_result(WSMessage(WSMsgType.TEXT, '{}', None))
        await turns(count)
        running.append(polling.cancel())
        assert cancelled(await outcome(polling)) is running[-1]
    assert running[0] and not running[-1]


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
async def test_reconnecting_from_the_event_of_a_move():
    async with Discord() as discord:
        done = []

        async def on_voice_state_update(member, before, after):
            if after.channel == discord.b and not done:
                done.append(await outcome(vc.move_to(discord.a)))

        vc = await discord.a.connect(timeout=0.5)
        discord.client.on_voice_state_update = on_voice_state_update
        discord.move(B)
        await soon(lambda: done)
        await soon(lambda: discord.channel == A and discord.served(vc))
        assert done == [None]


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


# --- Everything at once ---------------------------------------------------------


@pytest.mark.parametrize('seed', range(60, 120))
@fake_clock
async def test_random_programs(seed):
    rng = random.Random(seed)
    async with Discord(latency=0.002) as discord:
        order = ['state first', 'server first', 'mixed'][seed % 3]
        discord.place.state_first = order != 'server first'
        if order == 'mixed':
            discord.jitter = lambda: rng.random() * 0.01
        old, early = [], []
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
                    coro = move(vc, channel)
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

        async def move(vc, channel):
            await vc.move_to(channel, timeout=0.1)
            if not discord.followed(vc) or vc.channel != channel:
                early.append(channel)

        async def trouble():
            while loop.time() < end:
                await asyncio.sleep(rng.random() * 0.05)
                what = rng.choice(['kick', 'move', 'drop', 'reject'])
                if what == 'kick':
                    discord.kick()
                elif what == 'move' and discord.channel:
                    discord.move(A + B - discord.channel)
                elif what == 'drop' and discord.links:
                    discord.link.end(1006)
                elif what == 'reject':
                    discord.plan.clear()
                    discord.plan.append(4006)

        await asyncio.gather(user(), user(), user(), trouble())
        assert not early
        discord.plan.clear()
        # A registered client recovers or goes away. One that isn't registered leaves nothing behind.
        await soon(lambda: discord.served(discord.registered) if discord.registered else discord.channel is None, timeout=20)
        if discord.registered:
            await discord.registered.disconnect(force=True)
        await nothing_left(discord)


# --- A new gateway session ------------------------------------------------------
#
# Discord takes the bot out of voice when a gateway session ends. The next session doesn't say so, and nothing that the old
# one still owed the client ever comes.

DURING = pytest.mark.parametrize('away', ['refuses', 'swallows'])
KNOWS = pytest.mark.parametrize('knows', [True, False], ids=['known', 'unknown'])


async def end_session(discord, away='refuses', knows=True, pause=0.0):
    discord.lose_session(away=away, knows=knows)
    await asyncio.sleep(min(pause, 3))
    discord.away, discord.open = 'refuses', False  # By now the client has noticed that the connection is gone.
    await asyncio.sleep(max(pause - 3, 0))
    await settle()


async def replace_session(discord, away='refuses', knows=True, pause=0.0):
    await end_session(discord, away, knows, pause)
    discord.ready()
    await asyncio.sleep(pause)
    discord.create()


async def works(discord, vc, channel_id):
    """`vc` is back in that channel for good. It can move, and it notices a kick."""
    await soon(lambda: discord.served(vc), 300)
    assert vc.channel.id == discord.channel == channel_id
    assert vc.channel is discord.guild.get_channel(channel_id) and discord.registered is vc
    await quiet(discord)
    events = vc._connection._events
    assert (events.balance, events.leaves) == (0, [])
    assert len(voice_tasks()) == 1
    await moves_work(discord, vc)
    discord.kick()
    await nothing_left(discord)
    again = await discord.a.connect(timeout=5)
    assert discord.served(again)


@KNOWS
@DURING
@pytest.mark.parametrize('pause', [0, 3])
@fake_clock
async def test_a_new_session_anywhere_in_a_join(away, knows, pause):
    for count in range(0, 40, 1 if not pause else 3):
        async with Discord(latency=0) as discord:
            joining = asyncio.ensure_future(discord.a.connect(timeout=30))
            await turns(count)
            await replace_session(discord, away, knows, pause)
            error = await outcome(joining)
            if discord.refused:
                assert isinstance(error, ConnectionResetError)  # The join was never sent.
                await nothing_left(discord)
                continue
            assert error is None
            await works(discord, discord.registered, A)


@KNOWS
@DURING
@pytest.mark.parametrize('pause', [0, 60])
@fake_clock
async def test_a_new_session_anywhere_in_a_move(away, knows, pause):
    for count in range(0, 40, 1 if not pause else 3):
        async with Discord(latency=0) as discord:
            vc = await discord.a.connect(timeout=5)
            moving = asyncio.ensure_future(outcome(vc.move_to(discord.b, timeout=300)))
            await turns(count)
            await end_session(discord, away, knows, pause)
            done = moving.done()
            discord.ready()
            await asyncio.sleep(pause)
            discord.create()
            error = await moving
            if discord.refused:
                assert isinstance(error, ConnectionResetError)
                await works(discord, vc, A)
                continue
            assert error is None and (done or discord.served(vc))
            await works(discord, vc, B)


@KNOWS
@DURING
@pytest.mark.parametrize('pause', [0, 60])
@fake_clock
async def test_a_new_session_anywhere_in_a_leave(away, knows, pause):
    for count in range(0, 20, 1 if not pause else 3):
        async with Discord(latency=0) as discord:
            vc = await discord.a.connect(timeout=5)
            discord.gates['sent'].clear()  # The send takes a moment.
            leaving = asyncio.ensure_future(vc.disconnect())
            await turns(count)
            discord.gates['sent'].set()
            await turns(2)
            await replace_session(discord, away, knows, pause)
            await leaving
            await quiet(discord)
            assert discord.registered is None and not voice_tasks()
            if not knows:
                discord.lose_session()  # A leave that was never sent leaves the bot shown in voice until then.
                discord.ready()
                discord.create()
            again = await discord.a.connect(timeout=5)
            await works(discord, again, A)


@KNOWS
@DURING
@pytest.mark.parametrize('pause', [0, 60])
@pytest.mark.parametrize('code', [4006, 4014, 4015])
@fake_clock
async def test_a_new_session_anywhere_in_a_reconnect(away, knows, pause, code):
    steps = [n / 50 for n in range(6)] + [n / 7 for n in range(1, 20, 1 if not pause else 4)]
    for wait in steps:
        async with Discord() as discord:
            vc = await discord.a.connect(timeout=30)
            discord.link.end(code)
            await asyncio.sleep(wait)
            await replace_session(discord, away, knows, pause)
            await works(discord, vc, A)


@DURING
@pytest.mark.parametrize('pause', [0, 60])
@pytest.mark.parametrize('first', ['state', 'server'])
@fake_clock
async def test_a_new_session_while_a_client_follows_a_move(away, pause, first):
    """It goes to the last channel that it heard of."""
    for count in range(0, 40, 1 if not pause else 3):
        async with Discord(latency=0) as discord:
            vc = await discord.a.connect(timeout=30)
            discord.place.state_first = first == 'state'
            discord.move(B)
            await turns(count)
            await end_session(discord, away, pause=pause)
            channel = vc.channel.id
            discord.ready()
            discord.create()
            await works(discord, vc, channel)


@pytest.mark.parametrize('code', [4014, 4022])
@pytest.mark.parametrize('client', ['joins', 'reconnects', 'follows'])
@fake_clock
async def test_a_new_session_during_the_wait_for_a_move(client, code):
    """The voice server refuses the client, because the session is over, which the gateway hears of much later."""
    async with Discord() as discord:
        if client == 'joins':
            discord.plan.append(code)
            joining = asyncio.ensure_future(discord.a.connect(timeout=30))
        else:
            vc = await discord.a.connect(timeout=30)
            discord.plan.append(code)
            if client == 'follows':
                discord.move(B)
            else:
                discord.link.end(4006)
        await soon(lambda: len(discord.links) == (1 if client == 'joins' else 2) and discord.links[-1].ended.is_set(), 10)
        await settle()
        discord.lose_session()
        # Without the gateway, a call waits for as long as it takes, and connect() until its timeout.
        await asyncio.sleep(20 if client == 'joins' else 100)
        discord.ready()
        await asyncio.sleep(5 if client == 'joins' else 100)
        discord.create()
        if client == 'joins':
            assert await outcome(joining) is None
            vc = discord.registered
        await works(discord, vc, B if client == 'follows' else A)


@pytest.mark.parametrize('during', ['away', 'before the guild'])
@fake_clock
async def test_connect_times_out_without_the_gateway(during):
    async with Discord() as discord:
        discord.hold = True
        started = asyncio.get_running_loop().time()
        joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=10)))
        await asyncio.sleep(3)
        discord.lose_session()
        await asyncio.sleep(3)
        if during == 'before the guild':
            discord.ready()
        assert isinstance(await joining, asyncio.TimeoutError)
        assert asyncio.get_running_loop().time() - started == pytest.approx(10, abs=0.1)
        await nothing_left(discord)


@fake_clock
async def test_the_gateway_goes_away_between_two_attempts():
    async with Discord() as discord:
        discord.plan.append(4006)
        joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=30)))
        await soon(lambda: len(discord.ops) == 2)  # It has left, and waits for a second.
        discord.away, discord.open = 'refuses', False
        await asyncio.sleep(3)
        assert not joining.done() and not discord.refused
        discord.away, discord.open = None, True  # The same session
        assert await joining is None
        assert discord.served(discord.registered)


@pytest.mark.parametrize('reconnect, error', [(True, asyncio.TimeoutError), (False, ConnectionClosed)])
@fake_clock
async def test_a_refusal_without_the_gateway(reconnect, error):
    """4014 can be how the voice server tells that the gateway session is over. A new one would take the client back."""
    async with Discord() as discord:
        discord.plan.append(4014)
        joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=10, reconnect=reconnect)))
        await soon(lambda: discord.links and discord.links[-1].ended.is_set())
        discord.lose_session()
        assert isinstance(await joining, error)
        await nothing_left(discord)


@fake_clock
async def test_a_client_that_was_moved_while_reconnecting_waits_for_the_gateway():
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        discord.gates['open'].clear()
        discord.link.end(4006)
        await soon(lambda: vc._connection.state is ConnectionFlowState.got_both_voice_updates, 10)
        discord.move(B)
        await quiet(discord)
        discord.lose_session()
        await asyncio.sleep(60)
        discord.gates['open'].set()
        assert discord.registered is vc
        discord.ready()
        discord.create()
        await works(discord, vc, B)


@pytest.mark.parametrize('gateway', ['works', 'is silent'])
@pytest.mark.parametrize('was', ['reconnecting', 'joining again'])
@fake_clock
async def test_a_client_that_was_moved_keeps_trying(gateway, was):
    """No connect() waits for it, so nothing ends it but a refusal, as when it reconnects."""
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=2)
        discord.gates['open'].clear()
        if was == 'reconnecting':
            discord.link.end(4006)
        else:
            await replace_session(discord)
        await soon(lambda: vc._connection.state is ConnectionFlowState.got_both_voice_updates, 10)
        discord.move(B)
        await quiet(discord)
        if gateway == 'is silent':
            discord.lose_session(away='swallows')
        await asyncio.sleep(3)
        assert discord.registered is vc
        discord.gates['open'].set()
        if gateway == 'is silent':
            discord.away, discord.open = 'refuses', False
            discord.ready()
            discord.create()
        await works(discord, vc, B)


@pytest.mark.parametrize('code', [4014, 4021, 4022])
@fake_clock
async def test_a_client_that_was_moved_heeds_a_refusal(code):
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=2)
        discord.gates['open'].clear()
        discord.link.end(4006)
        await soon(lambda: vc._connection.state is ConnectionFlowState.got_both_voice_updates, 10)
        discord.move(B)
        await quiet(discord)
        discord.plan.append(code)
        discord.gates['open'].set()
        await soon(lambda: discord.registered is None, 10)
        await nothing_left(discord)


@fake_clock
async def test_a_client_without_reconnect_that_was_moved_tries_once():
    async with Discord() as discord:
        await discord.a.connect(timeout=2, reconnect=False)
        discord.gates['udp'].clear()
        discord.place.state_first = False
        discord.hold = True
        discord.move(B)
        await discord.deliver()
        await soon(lambda: len(discord.links) == 2 and discord.links[-1].authenticated)
        await discord.deliver()
        discord.hold = False
        await soon(lambda: discord.registered is None, 10)
        discord.gates['udp'].set()
        await nothing_left(discord)


@pytest.mark.parametrize('when', ['away', 'before the guild', 'with the guild'])
@fake_clock
async def test_moving_between_two_sessions(when):
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        discord.lose_session()
        if when == 'away':
            # It can't be sent, and the program hears that.
            assert isinstance(await outcome(vc.move_to(discord.b)), ConnectionResetError)
        discord.ready()
        assert not vc.is_connected()
        sent = len(discord.ops)
        if when == 'with the guild':
            discord.create()
        moving = asyncio.ensure_future(outcome(vc.move_to(discord.b) if when != 'away' else asyncio.sleep(0)))
        await asyncio.sleep(0 if when == 'with the guild' else 3)
        if when != 'with the guild':
            assert len(discord.ops) == sent
            discord.create()
        assert await moving is None
        await works(discord, vc, A if when == 'away' else B)


@fake_clock
async def test_only_a_move_that_still_waits_counts():
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        discord.ignores = True
        first = asyncio.ensure_future(outcome(vc.move_to(discord.b, timeout=None)))
        await asyncio.sleep(1)
        assert isinstance(await outcome(vc.move_to(discord.b, timeout=1)), asyncio.TimeoutError)
        discord.ignores = False
        await replace_session(discord)
        await soon(lambda: discord.served(vc), 10)
        assert vc.channel.id == B and await first is None
        sent = len(discord.ops)
        await vc.move_to(discord.b)  # It's there, and no move is on its way any more.
        assert len(discord.ops) == sent
        await works(discord, vc, B)


@fake_clock
async def test_an_earlier_move_ends_while_a_later_one_waits():
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        discord.ignores = True
        first = asyncio.ensure_future(outcome(vc.move_to(discord.b, timeout=1)))
        await asyncio.sleep(0.5)
        second = asyncio.ensure_future(outcome(vc.move_to(discord.b, timeout=100)))
        assert isinstance(await first, asyncio.TimeoutError)
        discord.ignores = False
        await replace_session(discord)
        assert await second is None
        await works(discord, vc, B)


@fake_clock
async def test_a_client_joins_once_when_its_guild_comes_late():
    """The wait doesn't count for the timeout of the connection. Otherwise, the client would leave and start again."""
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        discord.lose_session()
        discord.ready()
        sent = len(discord.ops)
        await asyncio.sleep(60)
        discord.create()
        await soon(lambda: discord.served(vc), 0.5)
        assert len(discord.ops) == sent + 1
        await works(discord, vc, A)


@pytest.mark.parametrize('code', [4014, 4021, 4022])
@fake_clock
async def test_a_refusal_in_the_new_session(code):
    async with Discord() as discord:
        await discord.a.connect(timeout=5)
        discord.plan.append(code)
        sent = len(discord.ops)
        await replace_session(discord)
        await soon(lambda: discord.registered is None, 10)
        await nothing_left(discord)
        assert len(discord.ops) == sent + 2  # A join and a leave


@pytest.mark.parametrize('knows', [True, False], ids=['known', 'unknown'])
@pytest.mark.parametrize('was', ['connected', 'reconnecting'])
@fake_clock
async def test_a_kick_while_joining_in_a_new_session(was, knows):
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        discord.gates['open'].clear()
        if was == 'reconnecting':
            # Discord never confirms this leave.
            discord.link.end(4006)
            await soon(lambda: len(discord.ops) == 3, 10)
            assert vc._connection._expecting_disconnect
        await replace_session(discord, knows=knows)
        await soon(lambda: vc._connection.state is ConnectionFlowState.got_both_voice_updates, 10)
        discord.kick()
        await soon(lambda: discord.registered is None, 10)
        discord.gates['open'].set()
        await nothing_left(discord)


@fake_clock
async def test_what_the_old_session_owed_does_not_count():
    """The answers to a leave and to a join get lost. A later kick isn't taken for one of them."""
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        discord.link.end(4006)
        await soon(lambda: len(discord.ops) == 3, 10)
        assert vc._connection._events.leaves and vc._connection._expecting_disconnect
        await replace_session(discord)
        await works(discord, vc, A)


@contextlib.contextmanager
def closing_slowly():
    """Closing a voice websocket takes until the event is set."""
    closing, close = asyncio.Event(), DiscordVoiceWebSocket.close

    async def slow_close(self, *args, **kwargs):
        await closing.wait()
        await close(self, *args, **kwargs)

    with patch.object(DiscordVoiceWebSocket, 'close', slow_close):
        yield closing


@fake_clock
async def test_a_client_without_reconnect_ends_after_a_move():
    """The handler of the move goes on after the session was replaced. The client has a runner then, and no connector."""
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=30, reconnect=False)
        discord.gates['udp'].clear()
        discord.place.state_first = False
        discord.hold = True
        discord.move(B)
        await discord.deliver()
        await soon(lambda: len(discord.links) == 2 and discord.links[-1].authenticated)
        with closing_slowly() as closing:
            state = asyncio.ensure_future(discord.deliver())
            await settle()
            discord.lose_session()
            discord.ready()
            await settle()
            closing.set()
            await state
            await settle()
        discord.gates['udp'].set()
        discord.create()
        await nothing_left(discord)
        assert vc.is_connected() is False


@fake_clock
async def test_what_is_left_of_the_old_session_does_not_count():
    """Discord moves the bot in the old session and then ends it, while the client still closes its websocket."""
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        with closing_slowly() as closing:
            discord.lose_session(knows=False)
            discord.ready()
            discord.create()
            await settle()
            discord.move(B)
            discord.kick()
            await quiet(discord)
            closing.set()
            await settle()
        await works(discord, vc, A)


@pytest.mark.parametrize('first', ['state', 'server'])
@pytest.mark.parametrize('during', ['connect', 'move_to', 'reconnect'])
@fake_clock
async def test_a_move_just_before_the_new_session_joins_does_not_count(during, first):
    """Discord still has the bot in voice in the old session. Somebody moves it there, and then the join arrives."""
    async with Discord() as discord:
        discord.place.state_first = first == 'state'
        waiting = None
        if during == 'connect':
            discord.hold = True
            waiting = asyncio.ensure_future(outcome(discord.a.connect(timeout=5)))
            await settle()
            discord.hold = False
        else:
            await discord.a.connect(timeout=5)
        discord.lose_session(knows=False)
        discord.ready()
        await settle()
        discord.hold = True
        discord.create()
        if during == 'move_to':
            waiting = asyncio.ensure_future(outcome(discord.registered.move_to(discord.a, timeout=5)))
        moved, _ = sorted(discord.place.join(B, move_members=True), key=lambda event: event[0] != STATE)
        discord.queue([moved])  # Only the old session gets the voice server.
        await settle()
        assert [name for name, _ in discord.pending] == (
            [STATE, STATE, SERVER] if first == 'state' else [STATE, SERVER, STATE]
        )
        discord.hold = False
        while discord.pending:
            await discord.deliver()
        assert waiting is None or await waiting is None
        await soon(lambda: discord.served(discord.registered), 5)
        await moves_work(discord, discord.registered)


@fake_clock
async def test_the_end_of_the_old_session_is_not_a_kick_for_a_new_client():
    """Its events arrive between connect() and the answer to that, the last move for the same channel."""
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        discord.lose_session(knows=False)
        discord.ready()
        await vc.disconnect()
        discord.create()
        discord.hold = True
        discord.move(B)
        discord.move(A)
        discord.kick()
        waiting = asyncio.ensure_future(outcome(discord.a.connect(timeout=5)))
        await settle()
        discord.hold = False
        while discord.pending:
            await discord.deliver()
        assert await waiting is None
        await works(discord, discord.registered, A)


@fake_clock
async def test_a_move_restarts_nothing_after_the_session_was_replaced():
    """A handler that was closing the websocket of a join goes on in the new session."""
    async with Discord() as discord:
        discord.gates['udp'].clear()
        joining = asyncio.ensure_future(discord.a.connect(timeout=30))
        await soon(lambda: discord.links and discord.links[-1].authenticated)
        with closing_slowly() as closing:
            discord.closes_sockets = False
            discord.move(B)
            await quiet(discord)
            discord.lose_session()
            discord.ready()
            await settle()
            sent = len(discord.ops)
            closing.set()
            await settle()
            assert len(discord.ops) == sent
        discord.gates['udp'].set()
        discord.create()
        assert await outcome(joining) is None
        await works(discord, discord.registered, B)


@fake_clock
async def test_disconnecting_between_two_sessions_waits_for_nothing():
    async with Discord() as discord:
        vc = await discord.a.connect(timeout=5)
        discord.lose_session()
        discord.ready()
        started = asyncio.get_running_loop().time()
        await vc.disconnect()
        assert asyncio.get_running_loop().time() == started
        discord.create()
        await nothing_left(discord)


@fake_clock
async def test_a_client_that_never_connected_joins_nothing():
    async with Discord() as discord:
        vc = VoiceClient(discord.client, discord.a)
        discord.client._connection._add_voice_client(discord.guild.id, vc)
        await replace_session(discord)
        await asyncio.sleep(5)
        assert discord.ops == [] and discord.registered is vc
        await vc.connect(reconnect=True, timeout=5)
        await works(discord, vc, A)
