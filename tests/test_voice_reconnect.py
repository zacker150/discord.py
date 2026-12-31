"""How a voice connection recovers. Discord is `Call` of tests/fakes, in memory and on virtual time unless UDP matters."""

import asyncio
import contextlib

import pytest

pytest.importorskip('nacl')
pytest.importorskip('davey')

from discord.errors import ClientException, ConnectionClosed
from discord.voice_state import ConnectionFlowState
from fakes.clock import fake_clock, settle, until
from fakes.voice import READY, Call


@contextlib.asynccontextmanager
async def in_voice(timeout=30.0, **options):
    """Discord with the bot in channel 100. `ops` has the channels that it asks for from now on, None to leave."""
    async with Call(**options) as call:
        await call.join(timeout=timeout)
        call.ops.clear()
        yield call


async def soon(condition):
    """Wait for something that must happen. On virtual time this takes no time, and otherwise the PC may be busy."""
    await asyncio.wait_for(until(condition), 60)


def served(call):
    state = call.state
    current = not call.memory or state.ws.ws is call.link
    return current and state.is_connected() and call.link.authenticated and state.socket.fileno() != -1


async def served_by(call, number):
    """Wait until the bot uses the websocket with this number. The first one is number 1."""
    await soon(lambda: len(call.links) >= number and served(call))


async def stays_served(call):
    links = len(call.links)
    await asyncio.sleep(20)  # Heartbeats follow the real time. Without their answers the bot reconnects after 30 s.
    assert served(call) and len(call.links) == links


@pytest.mark.parametrize('code', [1006, 4006, 4015])
@fake_clock
async def test_a_closed_connection_is_replaced(code):
    async with in_voice(memory=True) as call:
        call.link.end(code)
        await served_by(call, 2)
        await stays_served(call)
        assert call.ops == [None, 100]


@pytest.mark.parametrize('refusals', [[503], [0], [503] * 7], ids=['503', 'hangs up', 'seven times'])
@fake_clock
async def test_reconnecting_goes_on_until_it_works(refusals):
    async with in_voice(memory=True) as call:
        call.refuse.extend(refusals)
        call.link.end(1006)
        await asyncio.wait_for(until(lambda: len(call.links) == 2 and served(call)), 3600)
        assert not call.refuse
        assert call.guild.voice_client is call.bot


@fake_clock
async def test_reconnecting_goes_on_after_a_timeout():
    async with in_voice(memory=True) as call:
        call.gates['open'].clear()
        call.link.end(1006)
        await soon(lambda: call.ops.count(100) == 2)
        call.gates['open'].set()
        await served_by(call, 2)
        assert call.guild.voice_client is call.bot


@fake_clock
async def test_a_join_rejected_five_times_fails():
    async with Call(memory=True) as call:
        call.plan.extend([4006] * 5)
        with pytest.raises(ConnectionClosed):
            await call.join(timeout=60)
        assert call.state.state is ConnectionFlowState.disconnected
        assert len(call.links) == 5


@fake_clock
async def test_a_kick_ends_the_reconnecting():
    async with in_voice(memory=True) as call:
        await backing_off(call)
        call.queue(call.place.join(None))
        await soon(lambda: call.guild.voice_client is None)
        await asyncio.sleep(60)
        assert 100 not in call.ops


@fake_clock
async def test_disconnecting_ends_the_reconnecting():
    async with in_voice(memory=True) as call:
        await backing_off(call)
        await call.state.disconnect()
        assert call.guild.voice_client is None
        await asyncio.sleep(60)
        assert 100 not in call.ops
        assert call.state._runner.done()


async def backing_off(call):
    """The connection is lost, and the bot waits before it reconnects."""
    call.link.end(1006)
    await settle()
    assert call.link.close_code == 1006 and not call.ops


@fake_clock
async def test_a_new_server_after_a_reconnect_is_not_a_kick():
    async with in_voice(memory=True) as call:
        call.link.end(1006)
        await served_by(call, 2)
        call.ops.clear()
        call.queue([call.allocate()])
        await served_by(call, 3)
        await stays_served(call)
        assert call.ops == []


@fake_clock
async def test_a_new_server_that_cannot_be_reached_is_retried():
    async with in_voice(memory=True) as call:
        call.refuse.append(503)
        call.queue([call.allocate()])
        await served_by(call, 2)
        assert not call.refuse


@fake_clock
async def test_a_handshake_that_hangs_after_a_move_is_retried():
    async with in_voice(timeout=1, memory=True) as call:
        call.gates[READY].clear()
        call.queue([call.allocate()])
        await asyncio.wait_for(until(lambda: len(call.links) == 3), 10)
        call.gates[READY].set()
        await served_by(call, 3)


@fake_clock
async def test_disconnecting_closes_the_socket_without_the_gateway():
    async with in_voice(memory=True) as call:
        call.open = False
        await call.state.disconnect()
        assert call.link.left


@fake_clock
async def test_a_state_change_is_seen_however_early_it_comes():
    async with in_voice(memory=True) as call:
        wanted = ConnectionFlowState.got_voice_server_update
        waiting = asyncio.ensure_future(call.state._wait_for_state(wanted, timeout=5))
        await asyncio.sleep(0)  # It has just started to wait.
        call.state.state = wanted
        call.state.state = wanted
        await waiting


@pytest.mark.asyncio
async def test_the_reader_moves_on_to_a_new_socket():
    async with in_voice() as call:
        received = asyncio.Event()
        loop = asyncio.get_running_loop()
        call.state.add_socket_listener(lambda packet: packet == b'hello' and loop.call_soon_threadsafe(received.set))
        call.queue([call.allocate()])
        await asyncio.wait_for(served_by(call, 2), 5)
        call.say(b'hello')
        await asyncio.wait_for(received.wait(), 5)


@pytest.mark.asyncio
async def test_ip_discovery_asks_again_when_a_packet_is_lost():
    async with Call() as call:
        call.gates['udp'].clear()
        joining = asyncio.ensure_future(call.join())
        await soon(lambda: len(call.delayed) == 2)
        # Both answers arrive now.
        call.answer()
        call.answer()
        await joining
        host, port = call.state.socket.getsockname()
        assert (call.state.ip, call.state.port) == (host, port)


@pytest.mark.parametrize('again', [False, True], ids=['first join', 'after a leave'])
@fake_clock
async def test_a_kick_fails_the_join_at_once(again):
    async with Call(memory=True) as call:
        if again:
            await call.join()
        call.hold = True
        if again:
            await call.state.disconnect(cleanup=False)
        joining = asyncio.ensure_future(call.join())
        await soon(lambda: call.ops[-1:] == [100])
        for event in call.pending[:-1]:  # The voice server's event is still on its way.
            call.arrive(event)
        call.queue(call.place.join(None))
        call.arrive(call.pending[-1])
        started = asyncio.get_running_loop().time()
        with pytest.raises(ClientException):  # Not the TimeoutError of a join that got no answer.
            await joining
        assert asyncio.get_running_loop().time() == started


@fake_clock
async def test_a_move_while_joining_starts_over():
    async with Call(memory=True) as call:
        call.gates[READY].clear()
        joining = asyncio.ensure_future(call.join())
        await soon(lambda: call.links and call.link.authenticated)
        call.queue(call.place.join(101))
        call.gates[READY].set()
        await joining  # It follows the move, and nobody cancelled it.
        await served_by(call, 2)
        await stays_served(call)
        assert call.bot.channel.id == 101


@pytest.mark.parametrize('registered', [False, True])
@fake_clock
async def test_disconnecting_does_not_wait_for_news_that_cannot_come(registered):
    async with in_voice(memory=True) as call:
        if registered:
            call.open = False  # Discord never gets the leave.
        else:
            call.client._connection._remove_voice_client(call.guild.id)
        started = asyncio.get_running_loop().time()
        await call.state.disconnect(wait=True)
        assert asyncio.get_running_loop().time() == started
