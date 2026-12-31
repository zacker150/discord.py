"""How a voice connection recovers, with only the network replaced."""

import asyncio
import contextlib
import socket
import types
from unittest.mock import AsyncMock, Mock

import aiohttp
import pytest

from discord.client import Client
from discord.errors import ClientException, ConnectionClosed
from discord.gateway import DiscordVoiceWebSocket, DiscordWebSocket
from discord.flags import Intents
from discord.voice_state import ConnectionFlowState, VoiceConnectionState

PATIENCE = 30  # For things that must happen. The machine may be busy.


async def until(condition):
    """Wait for something that must happen."""

    async def wait():
        while not condition():
            await asyncio.sleep(0.005)

    await asyncio.wait_for(wait(), PATIENCE)


class VoiceSocket:
    """The voice server's end of a connection."""

    secret_key = b'key'
    seq_ack = -1

    def __init__(self):
        self.closed = asyncio.get_running_loop().create_future()

    async def poll_event(self):
        code = await asyncio.shield(self.closed)
        raise ConnectionClosed(Mock(close_code=code), shard_id=None, code=code)

    async def close(self, code=1000):
        if not self.closed.done():
            self.closed.set_result(code)


class FakeDiscord:
    """Answers one voice client's joins and leaves, and opens its voice sockets."""

    def __init__(self, monkeypatch):
        self.ops = []
        self.sockets = []
        self.failures = []  # What opening the next sockets raises.
        self.token = 0
        self.gateway_down = False
        channel = types.SimpleNamespace(id=10)
        channel.guild = types.SimpleNamespace(
            id=1,
            me=types.SimpleNamespace(voice=None),
            get_channel=lambda id: types.SimpleNamespace(id=id, guild=channel.guild),
            change_voice_state=self.change_voice_state,
        )
        channel.guild.voice_client = None  # Not registered, so there's no leave to wait for.
        self.answer_joins = True
        self.voice_client = Mock(loop=asyncio.get_running_loop(), channel=channel, guild=channel.guild)
        self.voice_client.client.is_closed.return_value = False
        self.state = VoiceConnectionState(self.voice_client)
        monkeypatch.setattr(DiscordVoiceWebSocket, 'from_connection_state', self.open_socket)
        monkeypatch.setattr('discord.voice_state.ExponentialBackoff.delay', lambda _: 0.01)

    async def change_voice_state(self, *, channel, **_):
        if self.gateway_down:
            raise aiohttp.ClientConnectionResetError('closing transport')
        self.ops.append('leave' if channel is None else 'join')
        if channel is None:
            self.send(self.state.voice_state_update({'channel_id': None}))
        elif self.answer_joins:
            self.moved_to(10)

    def moved_to(self, channel_id):
        self.send(self.state.voice_state_update({'channel_id': str(channel_id), 'session_id': 's'}))
        self.new_server()

    def new_server(self):
        self.token += 1
        self.send(
            self.state.voice_server_update({'token': f't{self.token}', 'guild_id': '1', 'endpoint': 'voice'}),
        )

    def send(self, coro):
        asyncio.get_running_loop().call_soon(asyncio.ensure_future, coro)

    async def open_socket(self, state, **_):
        if self.failures:
            raise self.failures.pop(0)
        state.ip = '127.0.0.1'
        self.sockets.append(VoiceSocket())
        return self.sockets[-1]

    async def connect(self):
        await self.state.connect(reconnect=True, timeout=PATIENCE, self_deaf=False, self_mute=False, resume=False)
        self.ops.clear()

    async def settle(self):
        """Give something that must not happen the time to do so."""
        await asyncio.sleep(0.3)

    async def served_by(self, number):
        """Wait until the client uses the socket with this number. The first one is number 1."""
        await until(lambda: len(self.sockets) >= number and self.served)

    def when_backing_off(self, monkeypatch, action):
        """Start `action` when the client begins to wait before it reconnects. It runs before the wait can end."""

        def delay(_):
            asyncio.ensure_future(action())
            return 0.1

        monkeypatch.setattr('discord.voice_state.ExponentialBackoff.delay', delay)

    @property
    def served(self):
        return self.state.is_connected() and self.state.ws is self.sockets[-1] and not self.sockets[-1].closed.done()


@pytest.mark.asyncio
@pytest.mark.parametrize('code', [1006, 4006, 4015])
async def test_a_closed_connection_is_replaced(monkeypatch, code):
    async with running(monkeypatch) as discord:
        await discord.state.ws.close(code)
        await discord.served_by(2)
        await discord.settle()
        assert discord.served
        assert discord.ops == ['leave', 'join']


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'failures',
    [
        [aiohttp.ClientError('503')],
        [OSError('no route to host')],
        [asyncio.TimeoutError()],
        [aiohttp.ClientError('503')] * 7,
    ],
)
async def test_reconnecting_goes_on_until_it_works(monkeypatch, failures):
    async with running(monkeypatch) as discord:
        discord.failures = list(failures)
        await discord.state.ws.close(1006)
        await discord.served_by(2)
        assert not discord.failures
        discord.voice_client.cleanup.assert_not_called()


@pytest.mark.asyncio
async def test_a_join_rejected_five_times_fails(monkeypatch):
    async def no_wait(_):
        pass

    async with running(monkeypatch) as discord:
        await discord.state.disconnect(cleanup=False)
        rejected = ConnectionClosed(Mock(close_code=4006), shard_id=None, code=4006)
        discord.failures = [rejected] * 5
        monkeypatch.setattr('discord.voice_state.asyncio.sleep', no_wait)
        with pytest.raises(ConnectionClosed):
            await discord.connect()
        assert discord.state.state is ConnectionFlowState.disconnected


@pytest.mark.asyncio
async def test_a_kick_ends_the_reconnecting(monkeypatch):
    async with running(monkeypatch) as discord:
        discord.when_backing_off(monkeypatch, lambda: discord.state.voice_state_update({'channel_id': None}))
        await discord.state.ws.close(1006)
        await until(lambda: discord.voice_client.cleanup.called)
        await discord.settle()
        assert 'join' not in discord.ops


@pytest.mark.asyncio
async def test_a_new_server_after_a_reconnect_is_not_a_kick(monkeypatch):
    async with running(monkeypatch) as discord:
        await discord.state.ws.close(1006)
        await discord.served_by(2)
        discord.ops.clear()
        discord.new_server()
        await discord.served_by(3)
        await discord.settle()
        assert discord.served
        assert discord.ops == []


@pytest.mark.asyncio
async def test_a_new_server_that_cannot_be_reached_is_retried(monkeypatch):
    async with running(monkeypatch) as discord:
        discord.failures = [aiohttp.ClientError('503')]
        discord.new_server()
        await discord.served_by(2)
        assert not discord.failures


@pytest.mark.asyncio
async def test_a_handshake_that_hangs_after_a_move_is_retried(monkeypatch):
    async with running(monkeypatch) as discord:
        handshake = discord.state._handshake_websocket

        async def hang():  # Only this handshake hangs, and only its timeout is short.
            monkeypatch.setattr(discord.state, '_handshake_websocket', handshake)
            discord.state.timeout = PATIENCE
            await asyncio.Event().wait()

        monkeypatch.setattr(discord.state, '_handshake_websocket', hang)
        discord.state.timeout = 0.1
        discord.new_server()
        await discord.served_by(3)


@pytest.mark.asyncio
async def test_disconnecting_closes_the_socket_without_the_gateway(monkeypatch):
    async with running(monkeypatch) as discord:
        discord.gateway_down = True
        await discord.state.disconnect()
        assert discord.sockets[-1].closed.done()


@pytest.mark.asyncio
async def test_a_state_change_is_seen_however_early_it_comes(monkeypatch):
    async with running(monkeypatch) as discord:
        wanted = ConnectionFlowState.got_voice_server_update
        waiting = asyncio.ensure_future(discord.state._wait_for_state(wanted, timeout=5))
        await asyncio.sleep(0)  # It has just started to wait.
        discord.state.state = wanted
        discord.state.state = wanted
        await waiting


@pytest.mark.asyncio
async def test_the_reader_moves_on_to_a_new_socket(monkeypatch):
    async with running(monkeypatch) as discord:
        received = asyncio.Event()
        loop = asyncio.get_running_loop()
        discord.state.add_socket_listener(lambda _: loop.call_soon_threadsafe(received.set))
        discord.state._socket_reader.resume()
        await asyncio.sleep(0.05)  # The reader is waiting on the old socket.
        discord.state._socket_reader.pause()
        discord.state.socket.close()
        discord.state._create_socket()
        discord.state.socket.bind(('127.0.0.1', 0))
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
            sender.sendto(b'hello', discord.state.socket.getsockname())
        await asyncio.wait_for(received.wait(), PATIENCE)


@pytest.mark.asyncio
async def test_ip_discovery_asks_again_when_a_packet_is_lost():
    loop = asyncio.get_running_loop()
    listeners = []
    sent = []
    reply = bytearray(74)
    reply[1] = 2
    reply[8:17] = b'127.0.0.1'

    async def sendall(_, packet):
        sent.append(packet)
        if len(sent) == 2:
            listeners[0](bytes(reply))
            listeners[0](bytes(reply))  # Both packets were answered after all.

    connection = Mock(ssrc=7, add_socket_listener=listeners.append)
    ws = Mock(_connection=connection, loop=Mock(wraps=loop, sock_sendall=sendall))
    assert await DiscordVoiceWebSocket.discover_ip(ws) == ('127.0.0.1', 0)
    assert len(sent) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('error', [aiohttp.ClientError('no route'), ConnectionResetError(10054, 'reset')])
async def test_the_first_gateway_connection_is_retried(monkeypatch, error):
    client = Client(intents=Intents.none())
    ws = Mock(poll_event=AsyncMock(side_effect=asyncio.CancelledError()))
    from_client = AsyncMock(side_effect=[error, ws])
    monkeypatch.setattr(DiscordWebSocket, 'from_client', from_client)
    monkeypatch.setattr('discord.client.ExponentialBackoff.delay', lambda _: 0)
    with pytest.raises(asyncio.CancelledError):
        await client.connect()
    assert from_client.await_count == 2
    assert not from_client.await_args.kwargs.get('resume')


@contextlib.asynccontextmanager
async def running(monkeypatch):
    """A fake Discord with the client in voice."""
    fake = FakeDiscord(monkeypatch)
    await fake.connect()
    try:
        yield fake
    finally:
        if fake.state._runner:
            fake.state._runner.cancel()
        fake.state._socket_reader.stop()


async def start_joining(discord):
    await discord.state.disconnect(cleanup=False)
    discord.sockets.clear()
    joining = asyncio.ensure_future(discord.connect())
    await asyncio.sleep(0)
    return joining


@pytest.mark.asyncio
async def test_a_kick_fails_the_join_at_once(monkeypatch):
    async with running(monkeypatch) as discord:
        discord.answer_joins = False
        joining = await start_joining(discord)
        await until(lambda: 'join' in discord.ops and discord.state._state_waiters and discord.state._disconnected.is_set())
        await discord.state.voice_state_update({'channel_id': None})  # The leave we sent.
        await discord.state.voice_state_update({'channel_id': None})
        with pytest.raises(ClientException):  # Not the TimeoutError of a join that got no answer.
            await joining


@pytest.mark.asyncio
async def test_a_move_while_joining_starts_over(monkeypatch):
    async with running(monkeypatch) as discord:
        handshake = discord.state._handshake_websocket
        monkeypatch.setattr(discord.state, '_handshake_websocket', asyncio.Event().wait)
        joining = await start_joining(discord)
        await until(lambda: discord.sockets)
        monkeypatch.setattr(discord.state, '_handshake_websocket', handshake)
        discord.answer_joins = False
        discord.moved_to(11)
        with pytest.raises(asyncio.CancelledError):
            await joining
        await discord.served_by(2)
        await discord.settle()
        assert discord.served
        assert discord.voice_client.channel.id == 11
        assert discord.state.socket.fileno() != -1


@pytest.mark.asyncio
@pytest.mark.parametrize('registered', [False, True])
async def test_disconnecting_does_not_wait_for_news_that_cannot_come(monkeypatch, registered):
    async with running(monkeypatch) as discord:
        if registered:
            discord.voice_client.guild.voice_client = discord.voice_client
            discord.gateway_down = True
        else:
            discord.send = lambda coro: coro.close()
        loop = asyncio.get_running_loop()
        started = loop.time()
        await discord.state.disconnect(wait=True)
        assert loop.time() - started < discord.state.timeout / 2


@pytest.mark.asyncio
async def test_disconnecting_ends_the_reconnecting(monkeypatch):
    async with running(monkeypatch) as discord:
        discord.when_backing_off(monkeypatch, discord.state.disconnect)
        await discord.state.ws.close(1006)
        await until(lambda: discord.voice_client.cleanup.called)
        await discord.settle()
        assert 'join' not in discord.ops
        assert discord.state._runner.done()
