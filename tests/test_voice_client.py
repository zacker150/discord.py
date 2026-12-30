"""What a program sees of voice clients: connect, move_to, disconnect and Client.close, at once and cancelled anywhere.

Only the two sockets are fake. The sections have the names of the bugs in specs/voice-client-api/README.md.
"""

import asyncio
import copy
import gc
import logging
import random
import sys
import threading
import time
import weakref
from unittest.mock import Mock

import pytest

from discord import ClientException, ConnectionClosed, VoiceClient, VoiceProtocol
from discord.gateway import DiscordVoiceWebSocket
from discord.voice_state import ConnectionFlowState, SocketReader
from fake_voice_gateway import A, B, outcome, quiet, running, until

pytestmark = pytest.mark.asyncio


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


async def test_the_basics():
    async with running() as discord:
        vc = await discord.a.connect(timeout=0.5)
        assert discord.served(vc)
        await vc.move_to(discord.b, timeout=0.5)
        assert discord.served(vc) and discord.place == B
        discord.sockets[-1].end(1006)
        await until(lambda: len(discord.sockets) == 3 and discord.served(vc), 5)
        await vc.disconnect()
        assert discord.registered is None and discord.place is None
        assert discord.served(await discord.a.connect(timeout=0.5))


# --- cancel ---------------------------------------------------------------------


@pytest.mark.parametrize('when', ['before it starts', 'while joining', 'as it finishes'])
async def test_cancelling_connect_disconnects(when):
    async with running() as discord:
        if when == 'as it finishes':
            joining = asyncio.ensure_future(discord.a.connect(timeout=0.5))
            # The library's own task ends in this turn of the loop. The caller hears of it in the next one.
            discord.on_handshake = lambda: asyncio.get_running_loop().call_soon(joining.cancel)
        else:
            joining = asyncio.ensure_future(discord.a.connect(timeout=0.5))
            await asyncio.sleep(0 if when == 'before it starts' else 0.005)
            joining.cancel()
        error = await outcome(joining)
        if when == 'as it finishes' and error is None:
            assert discord.served(discord.registered)  # It had finished.
            return
        assert cancelled(error)
        await nothing_left(discord)
        await discord.a.connect(timeout=0.5)


@pytest.mark.parametrize('answered', [False, True])
async def test_cancelling_connect_does_not_wait_for_discord(answered):
    async with running(latency=0.1) as discord:
        discord.ignore_joins = not answered
        discord.gates['handshake'].clear()
        joining = asyncio.ensure_future(discord.a.connect(timeout=5))
        await asyncio.sleep(0.2)
        loop = asyncio.get_running_loop()
        started = loop.time()
        joining.cancel()
        assert cancelled(await outcome(joining))
        assert loop.time() - started < 0.1
        discord.ignore_joins = False
        discord.gates['handshake'].set()
        await discord.a.connect(timeout=5)
        assert discord.served(discord.registered)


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


# --- restart --------------------------------------------------------------------


async def test_a_move_does_not_end_connect():
    async with running() as discord:
        discord.gates['handshake'].clear()
        joining = asyncio.ensure_future(discord.a.connect(timeout=1))
        await until(lambda: discord.sockets)
        discord.move(B)
        await asyncio.sleep(0.05)
        discord.gates['handshake'].set()
        assert await outcome(joining) is None  # Nobody cancelled it.
        assert discord.served(discord.registered)


# --- joining --------------------------------------------------------------------


@pytest.mark.parametrize('during', ['retry', 'open'])
async def test_disconnecting_ends_the_first_join(during):
    async with running() as discord:
        if during == 'retry':
            discord.rejections = 1
        else:
            discord.gates['open'].clear()
        joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=5)))
        if during == 'retry':
            await until(lambda: discord.ops == [A, None])
        else:
            await until(lambda: discord.registered and discord.registered._connection.state.name == 'got_both_voice_updates')
        await discord.registered.disconnect(force=True)
        discord.gates['open'].set()
        discord.ops.clear()
        await asyncio.sleep(2.2)
        assert A not in discord.ops
        assert joining.done()


@pytest.mark.parametrize(
    'during', ['the first join', 'a rejected join', 'a reconnect', 'the connection', 'a dropped connection']
)
async def test_a_lost_cancellation_does_not_bring_the_client_back(during):
    # Before Python 3.12, asyncio.wait_for can lose one. Receiving from the voice websocket uses it.
    async with running() as discord:
        lose = False
        original = discord.open_socket

        async def open_socket(connection, **kwargs):
            socket = await original(connection, **kwargs)
            poll_event = socket.poll_event

            async def poll():
                try:
                    await poll_event()
                except asyncio.CancelledError:
                    if not lose:
                        raise
                    discord.gates['handshake'].set()
                    if during == 'a rejected join':
                        socket.end(4006)
                    elif during == 'a dropped connection':
                        socket.end(1006)
                    else:  # What it had received was enough to go on.
                        socket.connection.ip, socket.secret_key = '127.0.0.1', b'key'

            socket.poll_event = poll
            return socket

        DiscordVoiceWebSocket.from_connection_state = open_socket
        discord.closes_sockets = False
        if during in ('the first join', 'a rejected join'):
            discord.gates['handshake'].clear()
            asyncio.ensure_future(outcome(discord.a.connect(timeout=5)))
            await until(lambda: discord.sockets)
        else:
            await discord.a.connect(timeout=5)
            if during == 'a reconnect':
                discord.gates['handshake'].clear()
                discord.sockets[-1].end(1006)
                await until(lambda: len(discord.sockets) == 2, 5)
        await quiet(discord)
        vc, lose = discord.registered, True
        if during in ('a rejected join', 'a dropped connection'):
            discord.gates['sent'].clear()  # So that the websocket ends before the library closes it.
        leaving = asyncio.ensure_future(vc.disconnect())
        await turns(5)
        discord.gates['sent'].set()
        await leaving
        lose = False
        await asyncio.sleep(10)
        assert not vc.is_connected()
        assert discord.ops[-1] is None
        await nothing_left(discord)


# --- handler --------------------------------------------------------------------


@pytest.mark.parametrize('event', ['a move', 'a new server'])
async def test_an_event_does_not_bring_a_disconnected_client_back(caplog, event):
    async with running() as discord:
        discord.gates['handshake'].clear()
        asyncio.ensure_future(outcome(discord.a.connect(timeout=0.5)))
        await until(lambda: discord.sockets)
        discord.gates['close'].clear()
        discord.closes_sockets = False
        if event == 'a move':
            discord.move(B)
        else:
            discord.token += 1
            discord.event('server', discord.token)
        await quiet(discord)  # The library is closing the socket, to start over.
        vc = discord.registered
        await vc.disconnect(force=True)
        discord.ops.clear()
        discord.gates['close'].set()
        await asyncio.sleep(0.1)
        assert discord.ops == []
        assert vc._connection.socket.fileno() == -1  # Closed.
        assert not caplog.records


async def test_an_old_event_does_not_restart_the_connection():
    async with running() as discord:
        discord.closes_sockets = False
        discord.gates['handshake'].clear()
        discord.gates['close'].clear()
        asyncio.ensure_future(outcome(discord.a.connect(timeout=0.5)))
        await until(lambda: discord.sockets)
        discord.move(B)  # Its handler closes the websocket, which takes a while.
        await quiet(discord)
        discord.gates['handshake'].set()
        discord.move(A)
        await until(lambda: discord.registered and discord.served(discord.registered))
        discord.gates['close'].set()  # The first handler goes on, but there's nothing left to do.
        await asyncio.sleep(0.7)
        assert discord.registered and discord.served(discord.registered)


async def test_a_disconnected_client_cannot_connect_again():
    async with running() as discord:
        vc = await discord.a.connect(timeout=5)
        await vc.disconnect()
        discord.ops.clear()
        with pytest.raises(ClientException):
            await vc.connect(timeout=5, reconnect=True)
        await asyncio.sleep(1)
        assert discord.ops == []


# --- force ----------------------------------------------------------------------


async def test_disconnecting_while_reconnecting():
    async with running() as discord:
        vc = await discord.a.connect(timeout=0.3)
        discord.gates['open'].clear()
        discord.sockets[-1].end(1006)
        await until(lambda: not vc.is_connected(), 5)
        await vc.disconnect()
        assert discord.registered is None
        await asyncio.sleep(0.1)
        assert discord.place is None
        assert vc._connection._runner.done()


# --- evict ----------------------------------------------------------------------


async def test_an_old_client_leaves_the_new_one_alone():
    async with running() as discord:
        old = await discord.a.connect(timeout=0.5)
        await old.disconnect()
        new = await discord.a.connect(timeout=0.5)
        await old.disconnect()
        assert discord.registered is new


async def test_an_old_client_leaves_the_new_one_connected():
    async with running() as discord:
        old = await discord.a.connect(timeout=0.5)
        await old.disconnect()
        new = await discord.a.connect(timeout=0.5)
        await old.disconnect(force=True)
        await asyncio.sleep(0.1)
        assert discord.registered is new and discord.served(new)


async def test_two_tasks_disconnect():
    async with running() as discord:
        vc = await discord.a.connect(timeout=0.5)

        async def restart():
            await vc.disconnect()
            return await discord.a.connect(timeout=0.5)

        new, _ = await asyncio.gather(restart(), vc.disconnect(force=True), return_exceptions=True)
        assert discord.registered is not None
        assert discord.registered is new


async def test_disconnect_returns_once_discord_has_answered():
    async with running(latency=0.1) as discord:
        vc = await discord.a.connect(timeout=30)
        loop = asyncio.get_running_loop()
        started = loop.time()
        await vc.disconnect()
        assert not discord.pending and loop.time() - started < 1


async def test_a_second_disconnect_waits_for_the_first():
    async with running(latency=0.1) as discord:
        vc = await discord.a.connect(timeout=5)
        first = asyncio.ensure_future(vc.disconnect())
        await asyncio.sleep(0.01)
        await vc.disconnect()
        assert discord.registered is None and not discord.pending
        assert discord.ops == [A, None]
        await first


# --- stale ----------------------------------------------------------------------


@pytest.mark.parametrize('why', ['timeout', 'rejected'])
async def test_connecting_after_a_failed_join(why):
    async with running() as discord:
        if why == 'timeout':
            discord.gates['handshake'].clear()
        else:
            discord.rejections = 1
        failure = await outcome(discord.a.connect(timeout=0.2, reconnect=False))
        assert failure is not None
        discord.gates['handshake'].set()
        assert await outcome(discord.a.connect(timeout=0.5)) is None


async def test_a_kick_after_a_failed_leave_is_noticed():
    async with running() as discord:
        vc = await discord.a.connect(timeout=5)
        voice_state = discord.client.ws.voice_state

        async def fail_to_leave(guild_id, channel_id, *args, **kwargs):
            if channel_id is None:
                raise ConnectionResetError('down')
            await voice_state(guild_id, channel_id, *args, **kwargs)

        discord.client.ws.voice_state = fail_to_leave
        discord.sockets[-1].end(1006)
        await until(lambda: discord.ops == [A, A], 5)
        await quiet(discord)
        discord.kick()
        await quiet(discord)
        assert discord.registered is None
        assert not vc.is_connected()


async def test_connecting_while_a_reconnect_is_unanswered():
    """A known limit: Discord's events don't say which client they are for. Only the first attempt may fail."""
    async with running(latency=0.05) as discord:
        vc = await discord.a.connect(timeout=0.5)
        discord.ops.clear()
        discord.sockets[-1].end(1006)
        await until(lambda: discord.ops == [None, A], 5)  # It has left and joined again, and heard of neither.
        await vc.disconnect(force=True)
        # It gets the answers to the old client's join and leave.
        await outcome(discord.a.connect(timeout=0.5))
        if discord.registered:
            await discord.registered.disconnect()
        await discord.a.connect(timeout=0.5)


# --- shutdown -------------------------------------------------------------------


async def test_closing_the_client_does_not_wait_for_events():
    async with running() as discord:
        await discord.a.connect(timeout=1)
        discord.reads = False  # Ctrl+C has cancelled the task that reads the gateway.
        loop = asyncio.get_running_loop()
        started = loop.time()
        await discord.client.close()
        assert loop.time() - started < 0.5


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


# --- rejoin ---------------------------------------------------------------------


@pytest.mark.parametrize('moves', ['one after the other', 'at once'])
async def test_a_move_while_joining_sends_nothing(moves):
    async with running(latency=0.02) as discord:
        discord.gates['handshake'].clear()
        asyncio.ensure_future(outcome(discord.a.connect(timeout=5)))
        await until(lambda: discord.sockets)
        discord.move(B)
        if moves == 'at once':
            discord.move(A)
        await asyncio.sleep(0.5)
        discord.gates['handshake'].set()
        await asyncio.sleep(0.5)
        assert discord.ops == [A]  # Discord has moved the bot already, so there's nothing to ask for.
        assert discord.served(discord.registered)


async def test_a_new_server_before_the_state_event():
    async with running() as discord:
        discord.state_first = False
        discord.latency = 1000  # The test delivers the events.
        joining = asyncio.ensure_future(discord.a.connect(timeout=5))
        await until(lambda: discord.pending)
        state = discord._events._queue.pop()
        discord.token += 1
        discord.event('server', discord.token)
        discord._events._queue.append(state)
        await discord.deliver(2)
        assert discord.sockets == []  # The voice server wants the session, which only the state event has.
        await discord.deliver(1)
        await joining
        assert len(discord.sockets) == 1 and discord.ops == [A]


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


# --- silent ---------------------------------------------------------------------


async def test_a_move_that_times_out_raises():
    async with running() as discord:
        vc = await discord.a.connect(timeout=0.5)
        discord.ignore_joins = True
        assert isinstance(await outcome(vc.move_to(discord.b, timeout=0.05)), asyncio.TimeoutError)


# --- movestate ------------------------------------------------------------------


async def test_a_cancelled_move_leaves_the_client_connected():
    async with running() as discord:
        vc = await discord.a.connect(timeout=0.5)
        discord.ignore_joins = True
        await outcome(asyncio.wait_for(vc.move_to(discord.b), 0.05))
        await asyncio.sleep(0.2)
        assert discord.sockets[-1].healthy
        assert vc.is_connected()


async def test_a_move_that_leaves_the_old_socket_open():
    async with running() as discord:
        vc = await discord.a.connect(timeout=0.5)
        discord.closes_sockets = False
        await outcome(vc.move_to(discord.b, timeout=0.3))
        await asyncio.sleep(0.2)
        assert discord.served(vc)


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


# --- arrive ---------------------------------------------------------------------


async def test_a_move_returns_in_the_new_channel():
    async with running(latency=0.05) as discord:
        vc = await discord.a.connect(timeout=0.5)
        discord.ignore_joins = True
        first = asyncio.ensure_future(vc.move_to(discord.b, timeout=0.05))
        await asyncio.sleep(0.02)
        second = asyncio.ensure_future(outcome(vc.move_to(discord.b, timeout=0.3)))
        await outcome(first)
        await asyncio.sleep(0.02)
        # The first one gave up and put the state back to connected, in the old channel.
        assert not second.done()


async def test_a_move_whose_state_event_comes_last():
    async with running() as discord:
        vc = await discord.a.connect(timeout=5)
        discord.ignore_joins = True  # The test answers instead.
        moving = asyncio.ensure_future(vc.move_to(discord.b, timeout=None))
        await asyncio.sleep(0.02)
        discord.place = B
        discord.token += 1
        discord.sockets[-1].end(4014)
        discord.event('server', discord.token)
        await until(lambda: len(discord.sockets) == 2 and vc.is_connected())
        discord.event('state', B)
        await quiet(discord)
        assert moving.done() and discord.served(vc)


# --- halves ---------------------------------------------------------------------


@pytest.mark.parametrize('first', ['state', 'server'])
@pytest.mark.parametrize('before', ['nothing', 'a new server', 'a new server and a failed request', 'a move'])
async def test_a_move_returns_on_the_new_server(before, first):
    async with running() as discord:
        vc = await discord.a.connect(timeout=5)
        target = discord.b
        if before.startswith('a new server'):  # An event that belongs to no move.
            discord.new_server()
        elif before == 'a move':
            await vc.move_to(discord.b, timeout=5)
            target = discord.a
        await quiet(discord)
        await until(lambda: discord.served(vc))
        if before.endswith('a failed request'):
            original, discord.client.ws.voice_state = discord.client.ws.voice_state, Mock(side_effect=ConnectionResetError)
            assert isinstance(await outcome(vc.move_to(target, timeout=5)), ConnectionResetError)
            discord.client.ws.voice_state = original
        discord.state_first = first == 'state'
        discord.latency = 1000  # The test delivers the events.
        moving = asyncio.ensure_future(vc.move_to(target, timeout=5))
        await turns(5)
        assert not moving.done()
        await discord.deliver(1)
        await turns(30)
        assert not moving.done()
        discord.gates['handshake'].clear()
        await discord.deliver(1)
        await turns(30)
        if first == 'state':
            assert not moving.done() and not vc.is_connected()  # It still has to connect.
        discord.gates['handshake'].set()
        await moving
        assert discord.served(vc)


async def test_moving_to_a_channel_whose_server_is_still_to_come():
    async with running() as discord:
        vc = await discord.a.connect(timeout=5)
        discord.new_server()
        await quiet(discord)
        await until(lambda: discord.served(vc))
        await vc.move_to(discord.b, timeout=5)  # Finds out that the new server came without a move.
        discord.closes_sockets = False
        discord.move(A)  # By a moderator, as the next one.
        await quiet(discord)
        await until(lambda: discord.served(vc))
        discord.latency = 1000
        discord.move(B)
        await discord.deliver(1)
        assert vc.channel.id == B and vc.is_connected()
        moving = asyncio.ensure_future(vc.move_to(discord.b, timeout=5))
        await turns(30)
        assert not moving.done()
        await discord.deliver(discord.pending)
        await moving
        assert discord.served(vc)


async def test_moving_on_from_a_channel_whose_server_is_still_to_come():
    async with running() as discord:
        vc = await discord.a.connect(timeout=5)
        discord.closes_sockets = False
        discord.latency = 1000
        discord.move(B)  # By a moderator.
        await discord.deliver(1)
        moving = asyncio.ensure_future(vc.move_to(discord.a, timeout=5))
        await turns(3)
        discord.token -= 1  # The voice server for B still lets the client in.
        for _ in range(2):  # The server for B, and the news of being in A.
            await discord.deliver(1)
            await turns(30)
        assert vc.is_connected() and vc.channel.id == A and not moving.done()
        discord.token += 1
        await discord.deliver(1)
        await moving
        assert discord.served(vc)


@pytest.mark.parametrize('order', ['BA12', 'B1A2', '1B2A', '12BA', '1BA2', 'B12A'])
async def test_two_moves_in_a_row(order):
    # Letters are state events, and digits server events.
    async with running() as discord:
        vc = await discord.a.connect(timeout=5)
        discord.held = []
        away = asyncio.ensure_future(outcome(vc.move_to(discord.b, timeout=5)))
        await turns(3)
        back = asyncio.ensure_future(outcome(vc.move_to(discord.a, timeout=5)))
        await turns(3)
        events = dict(zip('B1A2', discord.held))
        for name in order:
            discord.arrive(*events[name])
            await turns(30)
        # If it had to join again, those answers come last.
        later, discord.held = discord.held[4:], None
        for event in later:
            discord.arrive(*event)
        assert await back is None
        assert isinstance(await away, (type(None), asyncio.TimeoutError))
        await until(lambda: discord.served(vc), 10)
        assert discord.place == A
        # It knows where it stands, so the next move works as usual.
        await vc.move_to(discord.b, timeout=5)
        assert discord.served(vc) and discord.place == B


@pytest.mark.parametrize('first', ['state', 'server'])
@pytest.mark.parametrize('client', ['joins', 'reconnects'])
@pytest.mark.parametrize('who', ['moderator', 'program'])
@pytest.mark.parametrize('at_once', [True, False])
async def test_a_move_during_a_join(who, client, first, at_once):
    async with running() as discord:
        discord.state_first = first == 'state'
        joining = None
        if client == 'reconnects':
            await discord.a.connect(timeout=5)
        discord.gates['handshake'].clear()
        if client == 'reconnects':
            discord.sockets[-1].end(1006)
            await until(lambda: len(discord.sockets) == 2, 5)
        else:
            joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=5)))
            await until(lambda: discord.sockets)
        await quiet(discord)
        vc, moving = discord.registered, None
        discord.ops.clear()
        discord.latency = 1000
        if who == 'moderator':
            discord.move(B)
        else:
            moving = asyncio.ensure_future(outcome(vc.move_to(discord.b, timeout=5)))
            await turns(3)
        if at_once:
            await discord.deliver(2)
        else:
            opened = len(discord.sockets)
            await discord.deliver(1)
            await asyncio.sleep(0.5)
            if first == 'state':
                assert len(discord.sockets) == opened  # The old server wouldn't let it in.
            await discord.deliver(1)
        discord.gates['handshake'].set()
        for call in (joining, moving):
            assert call is None or await call is None
        await until(lambda: discord.served(vc))
        assert discord.ops == ([] if who == 'moderator' else [B])  # It never leaves.


@pytest.mark.parametrize('first', ['state', 'server'])
async def test_a_move_in_the_middle_of_a_join(first):
    async with running() as discord:
        discord.state_first = first == 'state'
        discord.latency = 1000
        joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=5)))
        await until(lambda: discord.pending)
        await discord.deliver(1)  # One of the two events of the join.
        moving = asyncio.ensure_future(outcome(discord.registered.move_to(discord.b, timeout=5)))
        await turns(3)
        discord.gates['handshake'].clear()
        for _ in range(3):
            await discord.deliver(1)
            await turns(30)
        discord.gates['handshake'].set()
        assert await moving is None and await joining is None
        assert discord.served(discord.registered) and discord.place == B


async def test_a_new_server_and_a_move_while_joining():
    # The server's event comes while the first websocket still closes. Only one connector may go on, with a socket.
    async with running() as discord:
        discord.state_first = False
        discord.closes_sockets = False
        discord.gates['handshake'].clear()
        joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=5)))
        await until(lambda: discord.sockets)
        await quiet(discord)
        discord.gates['close'].clear()
        discord.move(B)
        await quiet(discord)
        discord.gates['handshake'].set()
        await until(lambda: discord.served(discord.registered))
        discord.gates['close'].set()
        assert await joining is None
        await asyncio.sleep(10)
        assert discord.served(discord.registered)
        assert discord.ops == [A]


@pytest.mark.parametrize('client', ['connected', 'joining', 'moving'])
async def test_a_voice_server_that_is_not_ready(client):
    # An event without an endpoint says that another one follows.
    async with running() as discord:
        discord.closes_sockets = False
        joining = moving = None
        if client == 'joining':
            discord.gates['handshake'].clear()
            joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=5, reconnect=False)))
            await until(lambda: discord.sockets)
        else:
            vc = await discord.a.connect(timeout=5, reconnect=False)
        await quiet(discord)
        if client == 'moving':
            discord.held = []
            moving = asyncio.ensure_future(vc.move_to(discord.b, timeout=5))
            await turns(3)
            state, server = discord.held
            discord.arrive(*state)
            discord.arrive('no server', server[1])
            await turns(30)
            assert not moving.done()
            discord.held = None
        else:
            discord.token += 1
            discord.event('no server', discord.token)
            await quiet(discord)
        discord.event('server', discord.token)  # The endpoint is the one from before.
        await quiet(discord)
        discord.gates['handshake'].set()
        for call in (joining, moving):
            assert call is None or await call is None
        await until(lambda: discord.served(discord.registered))


# --- older ----------------------------------------------------------------------


@pytest.mark.parametrize('target', ['the first channel', 'a third channel', 'the same channel'])
async def test_an_older_move_does_not_override_a_newer_one(target):
    async with running(latency=0.05) as discord:
        third = copy.copy(discord.a)
        third.id = 12
        discord.guild._add_channel(third)
        channel = {'the first channel': discord.a, 'a third channel': third, 'the same channel': discord.b}[target]
        discord.gates['handshake'].clear()
        joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=30)))
        await until(lambda: discord.sockets)
        discord.closes_sockets = False
        discord.move(B)
        discord.gates['handshake'].set()
        await until(lambda: discord.ops == [A, None])
        vc = discord.registered
        await vc.move_to(channel, timeout=5)  # Newer than the event of the other move, which arrives after it.
        assert await joining is None
        assert discord.ops == [A, None, channel.id]
        assert discord.served(vc)


async def test_an_old_request_does_not_hide_a_move():
    # move_to() chose the channel before the client left, so the other move is newer.
    async with running(latency=0.05) as discord:
        vc = await discord.a.connect(timeout=5)
        await vc.move_to(discord.b, timeout=5)
        await quiet(discord)
        discord.closes_sockets = False
        discord.gates['sent'].clear()
        discord.ops.clear()
        discord.sockets[-1].end(1006)
        discord.on_leave = lambda: discord.move(A)  # Discord moves the bot just before it handles the leave.
        await until(lambda: discord.ops == [None], 5)
        await quiet(discord)
        discord.gates['sent'].set()
        await until(lambda: discord.served(vc), 10)
        assert discord.ops == [None, A]


# --- pending --------------------------------------------------------------------


async def test_moving_back_during_a_move():
    async with running(latency=0.05) as discord:
        vc = await discord.a.connect(timeout=0.5)
        first = asyncio.ensure_future(outcome(vc.move_to(discord.b)))
        await asyncio.sleep(0.01)
        await outcome(vc.move_to(discord.a, timeout=0.5))
        await asyncio.sleep(0.5)
        assert discord.place == A
        first.cancel()


@pytest.mark.parametrize('moderator', [False, True])
async def test_moving_back_while_older_events_arrive(moderator):
    async with running() as discord:
        vc = await discord.a.connect(timeout=5)
        discord.closes_sockets = False
        discord.latency = 1000  # The test delivers the events.
        if moderator:
            discord.move(B)
            discord.move(A)
            targets = [discord.b]
        else:
            targets = [discord.b, discord.a, discord.b]
        moves = [asyncio.ensure_future(outcome(vc.move_to(channel, timeout=5))) for channel in targets]
        await turns(3)
        assert discord.place == B
        discord.gates['open'].clear()
        await discord.deliver(3)  # In B, its server, and in A. The last move to B is still on its way.
        back = asyncio.ensure_future(vc.move_to(discord.a, timeout=5))
        await turns(3)
        assert not back.done()
        discord.gates['open'].set()
        discord.latency = 0
        await discord.deliver(discord.pending)
        await back
        await until(lambda: discord.served(vc))
        assert discord.place == A
        await asyncio.gather(*moves)


@pytest.mark.parametrize('how', ['fails', 'is held back'])
async def test_moving_back_after_a_request_that_was_not_sent(how):
    async with running(latency=0.05) as discord:
        vc = await discord.a.connect(timeout=5)
        away = asyncio.ensure_future(outcome(vc.move_to(discord.b)))
        await turns(3)

        async def voice_state(*_, **__):
            if how == 'fails':
                raise ConnectionResetError('down')
            await asyncio.sleep(60)  # As the rate limiter does.

        original, discord.client.ws.voice_state = discord.client.ws.voice_state, voice_state
        back = asyncio.ensure_future(outcome(vc.move_to(discord.a)))
        await turns(3)
        back.cancel()
        assert await back is not None
        discord.client.ws.voice_state = original

        await vc.move_to(discord.a, timeout=5)
        await until(lambda: not discord.pending and discord.served(vc))
        assert discord.place == A
        away.cancel()


async def test_moving_to_the_current_channel():
    async with running() as discord:
        vc = await discord.a.connect(timeout=5)
        await vc.move_to(discord.a)
        assert discord.ops == [A]
        discord.gates['open'].clear()
        discord.sockets[-1].end(1006)
        await until(lambda: not vc.is_connected())
        moving = asyncio.ensure_future(vc.move_to(discord.a))
        await asyncio.sleep(1)
        assert not moving.done()  # It isn't connected there.
        discord.gates['open'].set()
        await moving
        assert discord.served(vc)


# --- gone -----------------------------------------------------------------------


async def test_a_kick_ends_a_move():
    async with running() as discord:
        vc = await discord.a.connect(timeout=0.5)
        discord.ignore_joins = True
        moving = asyncio.ensure_future(outcome(vc.move_to(discord.b, timeout=None)))
        await asyncio.sleep(0.02)
        discord.kick()
        await asyncio.sleep(0.5)
        assert discord.registered is None
        assert isinstance(moving.result(), ClientException)


async def test_a_disconnected_client_cannot_move():
    async with running(latency=0.05) as discord:
        vc = await discord.a.connect(timeout=0.5)
        leaving = asyncio.ensure_future(vc.disconnect())
        await asyncio.sleep(0.01)
        assert isinstance(await outcome(vc.move_to(discord.b, timeout=0.3)), ClientException)
        await leaving
        assert discord.place is None


# --- swallow --------------------------------------------------------------------


async def test_a_cancelled_disconnect_raises():
    async with running(latency=0.1) as discord:
        vc = await discord.a.connect(timeout=1)
        leaving = asyncio.ensure_future(vc.disconnect())
        await asyncio.sleep(0.02)
        leaving.cancel()
        assert cancelled(await outcome(leaving))


@pytest.mark.parametrize('waits_for', ['close', 'leave'])
async def test_a_cancelled_disconnect_cleans_up_at_once(waits_for):
    async with running() as discord:
        vc = await discord.a.connect(timeout=30)
        discord.reads = False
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
async def test_cancel_disconnect_anywhere(twice, slow_close):
    for count in range(30):
        async with running(latency=0.001 if count % 2 else 0) as discord:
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
async def test_a_leave_that_is_not_confirmed_without_a_timeout(force):
    async with running() as discord:
        vc = await discord.a.connect(timeout=None)
        discord.ignore_joins = True
        discord.ops.clear()
        discord.sockets[-1].end(1006)
        await until(lambda: discord.ops == [None, A], 10)
        await quiet(discord)
        loop = asyncio.get_running_loop()
        start = loop.time()
        await asyncio.wait_for(vc.disconnect(force=force), 100)  # The bot isn't in voice, so Discord confirms nothing.
        assert 29 < loop.time() - start < 31
        await nothing_left(discord)


async def test_a_leave_that_is_not_confirmed():
    async with running() as discord:
        vc = await discord.a.connect(timeout=0.1)
        discord.reads = False
        assert await outcome(vc.disconnect()) is None
        assert discord.registered is None


# --- clock ----------------------------------------------------------------------


async def test_a_move_has_one_timeout():
    async with running() as discord:
        vc = await discord.a.connect(timeout=0.5)
        discord.ignore_joins = True
        moving = asyncio.ensure_future(outcome(vc.move_to(discord.b, timeout=0.2)))
        states = [ConnectionFlowState.got_voice_state_update, ConnectionFlowState.set_guild_voice_state]
        for i in range(10):  # What a reconnect that keeps failing does.
            await asyncio.sleep(0.1)
            vc._connection.state = states[i % 2]
        assert moving.done()


# --- channel --------------------------------------------------------------------


async def test_a_second_move_is_not_undone():
    async with running() as discord:
        vc = await discord.a.connect(timeout=0.5)
        discord.gates['open'].clear()
        discord.move(B)
        await until(lambda: vc._connection.state.name == 'got_voice_server_update')
        discord.ops.clear()
        discord.move(A)
        await asyncio.sleep(0.05)
        discord.gates['open'].set()
        await asyncio.sleep(0.3)
        assert B not in discord.ops
        assert discord.place == A


async def test_a_move_between_two_joins_is_not_undone():
    async with running(latency=0.05) as discord:
        discord.gates['handshake'].clear()
        joining = asyncio.ensure_future(discord.a.connect(timeout=30))
        await until(lambda: discord.sockets)
        discord.closes_sockets = False
        discord.move(B)  # This makes the token invalid. The client hears of it only after it has left.
        discord.gates['handshake'].set()
        vc = await joining
        assert discord.ops == [A, None, B]
        assert discord.served(vc) and discord.place == B


# --- late -----------------------------------------------------------------------


async def test_the_old_socket_closes_slowly():
    async with running() as discord:
        vc = await discord.a.connect(timeout=0.5)
        discord.closes_sockets = False
        discord.gates['close'].clear()
        discord.token += 1
        discord.event('server', discord.token)
        discord.event('server', discord.token)
        await until(lambda: len(discord.sockets) >= 2 and vc.is_connected())
        discord.gates['close'].set()  # The old server answers the close.
        await asyncio.sleep(0.2)
        assert discord.sockets[-1].healthy
        assert vc.is_connected()


# --- early ----------------------------------------------------------------------


async def test_a_join_is_answered_before_it_is_sent():
    async with running() as discord:
        discord.gates['sent'].clear()
        joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=0.5)))
        await until(lambda: discord.ops)
        await quiet(discord)
        discord.gates['sent'].set()
        assert await joining is None


async def test_a_leave_is_answered_before_it_is_sent():
    async with running() as discord:
        vc = await discord.a.connect(timeout=0.5)
        discord.ops.clear()
        discord.gates['sent'].clear()
        discord.sockets[-1].end(1006)
        await until(lambda: discord.ops == [None], 5)
        await quiet(discord)
        discord.gates['sent'].set()
        await asyncio.sleep(0.2)
        assert discord.registered is vc
        assert discord.served(vc)


# --- uncached -------------------------------------------------------------------


@pytest.mark.parametrize('who', ['moderator', 'program'])
async def test_a_channel_that_is_not_cached(who):
    # As for a guild from Client.fetch_guild.
    async with running() as discord:
        vc = await discord.a.connect(timeout=5)
        del discord.guild._channels[B]
        if who == 'moderator':
            discord.move(B)
            await quiet(discord)
        else:
            await vc.move_to(discord.b)
        await until(lambda: discord.served(vc))
        assert vc.channel.id == B and vc.guild is discord.guild
        assert discord.a.id == A
        discord.sockets[-1].end(1006)
        await until(lambda: len(discord.sockets) == 3 and discord.served(vc), 5)
        await vc.disconnect()
        await nothing_left(discord)


async def test_moving_to_a_channel_that_is_not_cached_between_two_joins():
    async with running() as discord:
        discord.rejections = 1
        joining = asyncio.ensure_future(discord.a.connect(timeout=30))
        await until(lambda: discord.ops == [A, None])
        await quiet(discord)
        del discord.guild._channels[B]
        await discord.registered.move_to(discord.b, timeout=30)
        vc = await joining
        assert discord.served(vc) and discord.place == B


async def test_a_protocol_without_a_channel_is_unregistered():
    async with running() as discord:
        vc = await discord.a.connect(cls=Protocol)
        vc.channel = None  # What get_channel gives for one that isn't cached.
        vc.cleanup()
        assert discord.registered is None


# --- Other orders and errors ----------------------------------------------------


@pytest.mark.parametrize('closes', [True, False])
@pytest.mark.parametrize('latency', [0, 0.02])
async def test_the_server_event_comes_first(closes, latency):
    async with running(latency=latency) as discord:
        discord.state_first = False
        discord.closes_sockets = closes
        vc = await discord.a.connect(timeout=1)
        for channel in (discord.b, discord.a):
            await vc.move_to(channel, timeout=1)
            await quiet(discord)
            await until(lambda: discord.served(vc))
        discord.move(B)
        await quiet(discord)
        await until(lambda: discord.served(vc) and discord.place == B)


async def test_a_kick_while_joining():
    async with running() as discord:
        discord.gates['handshake'].clear()
        joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=30)))
        await until(lambda: discord.sockets)
        await quiet(discord)
        loop = asyncio.get_running_loop()
        started = loop.time()
        discord.kick()
        assert isinstance(await joining, ClientException)
        assert loop.time() - started < 0.1
        await nothing_left(discord)


@pytest.mark.skipif(sys.version_info >= (3, 12), reason='asyncio.wait_for is safe')
async def test_a_cancelled_join_sends_nothing_after_the_leave():
    async with running(latency=0) as discord:
        for count in range(1, 13):
            joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=5)))
            await turns(count)
            await discord.registered.disconnect()
            await joining
            await nothing_left(discord)


@pytest.mark.parametrize('what', ['join', 'open', 'leave', 'close', 'stop'])
@pytest.mark.parametrize('error', [ConnectionResetError('down'), RuntimeError('bug')])
async def test_errors(what, error):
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
                DiscordVoiceWebSocket.from_connection_state = fail_async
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


@pytest.mark.parametrize('method', ['stop', 'cleanup'])
async def test_a_failing_subclass_does_not_hang_connect(method):
    def fail(self):
        getattr(VoiceClient, method)(self)
        raise RuntimeError('bug in a subclass')

    Client = type('Client', (VoiceClient,), {method: fail})

    async with running() as discord:
        discord.rejections = 1
        error = await outcome(asyncio.wait_for(discord.a.connect(cls=Client, reconnect=False), 2))
        assert isinstance(error, ConnectionClosed)
        assert discord.registered is None


async def test_a_client_that_gives_up_closes_its_websocket():
    async with running() as discord:
        discord.closes_sockets = False
        discord.gates['handshake'].clear()
        discord.gates['close'].clear()
        joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=0.2)))
        await until(lambda: discord.ops == [A, None])
        await turns(5)
        discord.gates['close'].set()
        assert isinstance(await joining, asyncio.TimeoutError)
        await nothing_left(discord)
        assert discord.sockets[0].finished


# --- Calls from events ----------------------------------------------------------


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

    async with running(threads=True) as discord:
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
        original = discord.open_socket

        async def open_socket(connection, **kwargs):
            socket = await original(connection, **kwargs)
            poll_event = socket.poll_event

            async def poll_and_disconnect():
                if (socket.secret_key is not None) == (when == 'connected'):
                    await connection.voice_client.disconnect()
                    unanswered.append(discord.pending)
                await poll_event()

            socket.poll_event = poll_and_disconnect
            return socket

        unanswered = []
        DiscordVoiceWebSocket.from_connection_state = open_socket
        await outcome(asyncio.wait_for(discord.a.connect(timeout=0.5), 2))
        await nothing_left(discord)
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


async def test_a_subclass_sees_every_call():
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


@pytest.fixture
def no_logs():
    # pytest keeps logged errors, and those refer to the client.
    logging.disable()
    yield
    logging.disable(logging.NOTSET)


@pytest.mark.parametrize('how', ['failed', 'moved'])
async def test_an_ended_client_can_be_deleted(no_logs, how):
    async with running() as discord:
        discord.rejections = int(how == 'failed')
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
        discord.sockets.clear()
        await asyncio.sleep(0.5)
        for thread in threading.enumerate():
            if isinstance(thread, SocketReader):
                thread.join(10)
        del thread
        gc.collect()
        assert vc() is None


# --- Everything at once ---------------------------------------------------------


@pytest.mark.parametrize('seed', range(60))
async def test_random_programs(seed):
    rng = random.Random(seed)
    async with running(latency=0.002) as discord:
        order = ['state first', 'server first', 'mixed'][seed % 3]
        discord.state_first = order != 'server first'
        if order == 'mixed':
            discord.jitter = lambda _: rng.random() * 0.01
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
                elif what == 'move' and discord.place:
                    discord.move(A + B - discord.place)
                elif what == 'drop' and discord.sockets:
                    discord.sockets[-1].end(1006)
                elif what == 'reject':
                    discord.rejections = 1

        await asyncio.gather(user(), user(), user(), trouble())
        assert not early
        discord.rejections = 0
        # A registered client recovers or goes away. One that isn't registered leaves nothing behind.
        await until(lambda: discord.served(discord.registered) if discord.registered else discord.place is None, timeout=20)
        if discord.registered:
            await discord.registered.disconnect(force=True)
        await nothing_left(discord)
