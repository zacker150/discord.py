"""How a client connects, resumes, reconnects and closes, against a fake Discord. Grouped by the bug that a test is for."""

import asyncio
import concurrent.futures
import json
import threading
import types

import aiohttp
import pytest
import pytest_asyncio

import discord
from discord.gateway import KeepAliveHandler

from fake_gateway_server import (
    DEFAULT,
    HEARTBEAT,
    RECONNECT,
    RESUME,
    RESUME_HOST,
    Client,
    FakeGateway,
    ended,
    refuse_login,
    settle,
    until,
)


@pytest_asyncio.fixture
async def gateway(monkeypatch):
    async with FakeGateway.run(monkeypatch) as gateway:
        yield gateway


class HeldClient(Client):
    """Stays in the hook with this name when it gets there for the first time."""

    def __init__(self, hook, gate, **options):
        super().__init__(**options)
        self.hold = hook
        self.gate = gate

    async def _pause(self, hook):
        if self.hold == hook:
            self.hold = None
            await self.gate()

    async def setup_hook(self):
        await self._pause('setup_hook')

    async def before_identify_hook(self, shard_id, *, initial=False):
        await self._pause('before_identify_hook')


def held_client(gateway, hook, cls=HeldClient):
    """A client that is held in a hook, and the gate that holds it."""
    gate = gateway.gate()
    return gateway.client(lambda **options: cls(hook, gate, **options)), gate


async def close(client):
    await ended(asyncio.create_task(client.close()), 'close()')


async def closed(client, task):
    await close(client)
    await ended(task, 'start() to return')


# BareFallbackUrl: the fallback after a 5xx doesn't ask for the version, encoding and compression that the client decodes


@pytest.mark.asyncio
async def test_fallback_after_a_5xx_asks_for_the_same_format(gateway):
    client = gateway.client()
    task, first = await gateway.connected(client)

    gateway.hosts[RESUME_HOST] = 503
    await first.send(RECONNECT)

    second = await gateway.connection(2, login=True)
    assert second.path == DEFAULT
    assert first.query.keys() == {'v', 'encoding', 'compress'}
    assert second.query == first.query
    await closed(client, task)


# DispatchAfterClose: connect() dies of an AttributeError if it dispatches an event after close()


@pytest.mark.asyncio
async def test_disconnect_event_after_close(gateway):
    class Listening(HeldClient):
        seen = 0

        async def on_disconnect(self):
            self.seen += 1

    client, gate = held_client(gateway, 'before_identify_hook', Listening)
    task = gateway.start(client)
    await gate.reached()
    await client.close()
    gate.open()

    await ended(task, 'start() to return')
    await until(lambda: client.seen == 1, 'on_disconnect')


# CloseCodeLost: Discord receives 4000 instead of 1000, so the session stays alive and the bot can look online


@pytest.mark.asyncio
async def test_close_ends_the_session_at_discord(gateway):
    client = gateway.client()
    task, connection = await gateway.connected(client)
    await settle()

    await closed(client, task)
    await until(lambda: not connection.open, 'the connection to close')
    assert connection.close_code == 1000
    assert not gateway.sessions[0].alive


# HeartbeatReplyQueued: the client waits for the limit on sending before it answers a heartbeat request, and reads nothing


async def reach_the_limit(client):
    for _ in range(200):
        if client.is_ws_ratelimited():
            return
        await client.change_presence()
    raise AssertionError('200 messages, and the client is not rate limited')


@pytest.mark.asyncio
async def test_heartbeat_request_is_answered_while_ratelimited(gateway):
    client = gateway.client()
    task, connection = await gateway.connected(client)
    await reach_the_limit(client)

    before = connection.heartbeats
    await connection.send(HEARTBEAT)
    await until(lambda: connection.heartbeats > before, 'the heartbeat')
    await closed(client, task)


@pytest.mark.parametrize('ratelimited', [False, True])
@pytest.mark.asyncio
async def test_answer_to_a_heartbeat_request_is_a_debug_event(gateway, ratelimited):
    class Listening(Client):
        sent = []

        async def on_socket_raw_send(self, payload):
            self.sent.append(json.loads(payload))

    client = gateway.client(Listening, enable_debug_events=True)
    task, connection = await gateway.connected(client)
    if ratelimited:
        await reach_the_limit(client)
    await settle()
    client.sent.clear()

    before = connection.heartbeats
    await connection.send(HEARTBEAT)
    await until(lambda: connection.heartbeats > before, 'the heartbeat')
    await settle()
    assert client.sent == [connection.received[-1]]
    await closed(client, task)


# OrphanConnection: a connection that the client gave up stays open, and its thread keeps sending heartbeats


@pytest.mark.asyncio
async def test_attempt_that_is_cancelled_is_closed(gateway):
    client, gate = held_client(gateway, 'before_identify_hook')
    task = gateway.start(client)
    await gate.reached()
    connection = await gateway.connection(1)

    task.cancel()
    await until(task.done, 'start() to end')
    assert task.cancelled()
    await until(lambda: not connection.open, 'the connection to close')
    await until(lambda: not gateway.threads, 'the heartbeat thread to end')


@pytest.mark.asyncio
async def test_cancelled_attempt_does_not_wait_for_discord(gateway):
    client, gate = held_client(gateway, 'before_identify_hook')
    task = gateway.start(client)
    await gate.reached()
    connection = await gateway.connection(1)
    connection.stop_reading()

    task.cancel()
    await until(task.done, 'start() to end')
    assert task.cancelled()
    connection.abort()


@pytest.mark.asyncio
async def test_attempt_is_closed_if_its_hook_closes_the_client(gateway):
    class Closing(Client):
        async def before_identify_hook(self, shard_id, *, initial=False):
            await self.close()

    client = gateway.client(Closing)
    await ended(gateway.start(client), 'start() to return')
    assert client.is_closed()
    await until(lambda: not gateway.threads, 'the heartbeat thread to end')


def fail_next_send(monkeypatch, error):
    """Raise this error when a client sends its next message."""
    send = aiohttp.ClientWebSocketResponse.send_str
    failures = [error]

    async def fail_once(self, *args, **kwargs):
        if failures:
            raise failures.pop()
        return await send(self, *args, **kwargs)

    monkeypatch.setattr(aiohttp.ClientWebSocketResponse, 'send_str', fail_once)


@pytest.mark.asyncio
async def test_disconnect_event_does_not_wait_for_discord(gateway, monkeypatch):
    class Listening(Client):
        disconnects = 0

        async def on_disconnect(self):
            self.disconnects += 1

    client = gateway.client(Listening)
    task, connection = await gateway.connected(client)
    connection.stop_reading()
    fail_next_send(monkeypatch, ConnectionResetError('the network is gone'))
    await connection.send(HEARTBEAT)

    await until(lambda: client.disconnects == 1, 'on_disconnect')
    # The client waits for the answer to its close frame now, and can be cancelled there
    assert not task.done()
    task.cancel()
    await until(task.done, 'start() to end')
    await settle()
    assert client.disconnects == 1
    connection.abort()


@pytest.mark.parametrize('errno', [32, 10054])
@pytest.mark.asyncio
async def test_connection_is_closed_if_a_reply_fails(gateway, monkeypatch, errno):
    client = gateway.client()
    task, first = await gateway.connected(client)
    fail_next_send(monkeypatch, ConnectionResetError(errno, 'the network is gone'))
    await first.send(HEARTBEAT)

    second = await gateway.connection(2, login=True)
    await until(lambda: not first.open, 'the first connection to close')
    await until(lambda: len(gateway.threads) == 1, 'the first heartbeat thread to end')
    # The connection had worked, so the session goes on at the resume URL. After a reset that happens at once
    assert (second.path, second.login) == (RESUME_HOST, RESUME)
    assert gateway.history.count('pause') == (0 if errno == 10054 else 1)
    await closed(client, task)


# ThreadOutlivesLoop: the heartbeat thread waits forever for an event loop that is closed


@pytest.mark.filterwarnings('ignore:coroutine .* was never awaited:RuntimeWarning')
@pytest.mark.parametrize('heartbeat_timeout', [60.0, -1.0], ids=['sending', 'closing'])
def test_heartbeat_thread_ends_with_the_loop(monkeypatch, heartbeat_timeout):
    """The loop is closed after the thread scheduled a heartbeat, or the closing of a silent connection."""
    give_up = threading.Event()
    result = concurrent.futures.Future.result

    def short_result(self, timeout=None):
        # The thread waits 10 s at a time
        while True:
            if give_up.is_set():
                raise RuntimeError('the test is over')
            try:
                return result(self, 0.01)
            except concurrent.futures.TimeoutError:
                if timeout is not None:
                    raise

    monkeypatch.setattr(concurrent.futures.Future, 'result', short_result)
    scheduled = threading.Event()

    class Loop(asyncio.SelectorEventLoop):
        def call_soon_threadsafe(self, *args, **kwargs):
            handle = super().call_soon_threadsafe(*args, **kwargs)
            scheduled.set()
            return handle

    async def nothing(*args):
        pass

    loop = Loop()
    ws = types.SimpleNamespace(
        HEARTBEAT=1,
        sequence=None,
        thread_id=threading.get_ident(),
        loop=loop,
        send_heartbeat=nothing,
        close=nothing,
        _max_heartbeat_timeout=heartbeat_timeout,
    )
    thread = KeepAliveHandler(ws=ws, interval=0.001, shard_id=None)
    thread.start()
    try:
        assert scheduled.wait(10)
        loop.close()
        thread.join(5)
        assert not thread.is_alive()
    finally:
        loop.close()
        give_up.set()
        thread.stop()
        thread.join(10)


# CloseCalledTwice: connect() calls the bot's own close() again after the bot closed itself


@pytest.mark.asyncio
async def test_overridden_close_runs_once(gateway):
    class Counting(Client):
        calls = 0

        async def on_ready(self):
            await self.close()

        async def close(self):
            self.calls += 1
            await super().close()

    client = gateway.client(Counting)
    async with client:  # as in Client.run
        await ended(gateway.start(client, reconnect=False), 'start() to return')
    assert client.calls == 1


# PrivilegedLeavesOpen: PrivilegedIntentsRequired is raised with the client and its HTTP session still open


@pytest.mark.asyncio
async def test_privileged_intents_required_closes_the_client(gateway):
    gateway.hosts[DEFAULT] = refuse_login(4014)
    client = gateway.client()

    with pytest.raises(discord.PrivilegedIntentsRequired):
        await ended(gateway.start(client), 'start() to raise')
    assert client.is_closed()
    assert [session.closed for session in gateway.http_sessions] == [True]


# What works and has to stay that way


@pytest.mark.asyncio
async def test_disconnect_event_when_closed_while_reading(gateway):
    class Listening(Client):
        async def on_disconnect(self):
            pass

    client = gateway.client(Listening)
    task, _ = await gateway.connected(client)
    await settle()
    await closed(client, task)


@pytest.mark.parametrize('own_loop', [False, True])
@pytest.mark.asyncio
async def test_dispatch_from_another_thread(gateway, own_loop):
    """For example the `after` callback of VoiceClient.play, or a web server that runs next to the bot."""
    where = []

    class Listening(Client):
        async def on_song_end(self):
            where.append((threading.current_thread(), asyncio.get_running_loop()))

    client = gateway.client(Listening)
    task, _ = await gateway.connected(client)

    async def dispatch():
        client.dispatch('song_end')

    target = (lambda: asyncio.run(dispatch())) if own_loop else (lambda: client.dispatch('song_end'))
    thread = threading.Thread(target=target)
    thread.start()
    await until(lambda: where, 'on_song_end')
    await until(lambda: not thread.is_alive(), 'the thread')
    assert where == [(threading.current_thread(), asyncio.get_running_loop())]
    await closed(client, task)


@pytest.mark.filterwarnings('ignore:coroutine .* was never awaited:RuntimeWarning')
@pytest.mark.asyncio
async def test_dispatch_before_the_client_has_a_loop(gateway):
    class Listening(Client):
        async def on_song_end(self):
            pass

    with pytest.raises(AttributeError, match='loop attribute cannot be accessed'):
        gateway.client(Listening).dispatch('song_end')


@pytest.mark.asyncio
async def test_heartbeat_thread_ends_if_closing_times_out():
    async def time_out(code):
        raise asyncio.TimeoutError

    ws = types.SimpleNamespace(
        thread_id=threading.get_ident(), loop=asyncio.get_running_loop(), close=time_out, _max_heartbeat_timeout=-1.0
    )
    thread = KeepAliveHandler(ws=ws, interval=0.001, shard_id=None)
    thread.start()
    await until(lambda: not thread.is_alive(), 'the thread to end')
