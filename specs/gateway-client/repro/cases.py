"""One case per bug. Each returns ``(reproduced, evidence)``.

A case that doesn't get to the moment where the bug can happen raises an error, and so does one that ends in a way that
is neither the bug nor the correct behavior. ``python run.py`` runs all of them, each in its own process.
"""

import asyncio
import contextlib
import logging
import threading
import zlib
import json

import aiohttp

import discord
from discord import app_commands
from discord.backoff import ExponentialBackoff
from discord.gateway import DiscordClientWebSocketResponse, DiscordWebSocket, KeepAliveHandler
from discord.http import HTTPClient

from fake_discord import (
    ACK, HEARTBEAT, IDENTIFY, INVALID, RECONNECT, RESUME, DISPATCH,
    FakeDiscord, NoWaitClient, make_client, outcome, reached, until, verdict,
)  # fmt: skip


def backoff(seconds):
    """Pin the random wait between attempts. The real one is up to 2 s at first and up to 1024 s later."""
    delays = []

    def delay(self):
        delays.append(seconds)
        return seconds

    ExponentialBackoff.delay = delay
    return delays


async def normal(server, conn):
    await conn.hello()
    first = await next_login(conn)
    if first == IDENTIFY:
        await conn.ready(server)
    else:
        await conn.send(DISPATCH, {}, t='RESUMED', s=2)
    await conn.read_forever()


async def next_login(conn):
    """Read until the client identifies or resumes. Returns which."""
    async for msg in conn.ws:
        message = json.loads(msg.data)
        conn.received.append(message)
        if message['op'] == HEARTBEAT:
            await conn.send(ACK)
        elif message['op'] in (IDENTIFY, RESUME):
            return message['op']
    await asyncio.sleep(3600)


def logged_in(conn):
    return bool(conn.ops(IDENTIFY) or conn.ops(RESUME))


def live_connections(server):
    return [c for c in server.connections if logged_in(c) and not c.ws.closed]


def heartbeat_threads():
    return [t for t in threading.enumerate() if isinstance(t, KeepAliveHandler)]


@contextlib.asynccontextmanager
async def running(client):
    task = asyncio.create_task(client.start('token'))
    try:
        yield task
    finally:
        task.cancel()
        # Shard.reidentify can swallow the cancellation, and before Python 3.12 the task then goes on
        await asyncio.wait([task], timeout=5)
        with contextlib.suppress(BaseException):
            await asyncio.wait_for(client.close(), 2)


async def first_connection_dropped():
    async def on_connection(server, conn):
        if conn.number == 1:
            return await conn.ws.close(code=4000)
        await normal(server, conn)

    backoff(0.01)
    async with FakeDiscord(on_connection) as server:
        client = make_client()
        async with running(client) as task:
            await reached(lambda: task.done() or len(server.connections) > 1, 'after the drop')
            ended, count = await outcome(task, 0.5), len(server.connections)
            return verdict(
                ended.startswith('AttributeError'),
                ended == 'running' and count == 2,
                f'connect(): {ended}; connections: {count}',
            )


async def close_while_waiting_for_hello():
    async def on_connection(server, conn):
        await conn.read_forever()

    async with FakeDiscord(on_connection) as server:
        client = make_client()
        async with running(client) as task:
            await reached(lambda: server.connections, 'connected')
            await asyncio.sleep(0.1)
            await client.close()
            ended = await outcome(task, 2)
            return verdict(ended.startswith('AttributeError'), ended == 'returned', f'connect() after close(): {ended}')


async def resume_without_session():
    # The connection drops between IDENTIFY and READY. This Discord closes with 4002 (invalid payload) after a
    # RESUME with a null session ID. The real one answers with INVALID_SESSION, so there the client logs in next.
    async def on_connection(server, conn):
        await conn.hello()
        await next_login(conn)
        await conn.ws.close(code=4000 if conn.number == 1 else 4002)

    backoff(0.01)
    async with FakeDiscord(on_connection) as server:
        client = make_client()
        async with running(client):
            await reached(lambda: len(server.connections) >= 20, 'dropped 20 times', 15)
            resumes = [r for c in server.connections for r in c.ops(RESUME)]
            null = [r for r in resumes if r['session_id'] is None]
            identifies = sum(len(c.ops(IDENTIFY)) for c in server.connections)
            return verdict(
                len(null) > 1,
                not resumes and identifies >= 19,
                f'{len(null)} RESUMEs with session_id=None, {identifies} IDENTIFY',
            )


async def identify_at_resume_url():
    async def on_connection(server, conn):
        await conn.hello()
        op = await next_login(conn)
        if conn.number == 1:
            await conn.ready(server)
            await conn.send(RECONNECT)
        elif op == RESUME:
            await conn.send(INVALID, False)
        else:
            await conn.ready(server)
        await conn.read_forever()

    async with FakeDiscord(on_connection) as server:
        client = make_client()
        async with running(client):
            await reached(
                lambda: len(server.connections) >= 3 and server.connections[2].ops(IDENTIFY),
                'started a new session after the refused RESUME',
                10,
            )
            path = server.connections[2].path
            return verdict(
                path == '/resume',
                path == '/gw',
                f'IDENTIFY for the new session went to {path}; ws paths: {[c.path for c in server.connections]}',
            )


async def dead_resume_url():
    async def on_connection(server, conn):
        await conn.hello()
        await next_login(conn)
        await conn.ready(server)
        if conn.number == 1:
            server.resume_status = 0  # the resume host is gone; the default gateway is fine
            await conn.send(RECONNECT)
        await conn.read_forever()

    delays = backoff(0.01)
    async with FakeDiscord(on_connection) as server:
        client = make_client()
        async with running(client):
            await reached(
                lambda: len(client.dials) >= 21 or len(server.connections) > 1, 'connected again or tried 20 times', 15
            )
            paths = [u.path for u in client.dials[1:]]
            return verdict(
                len(paths) >= 20 and set(paths) == {'/resume'},
                len(server.connections) > 1 and paths[0] == '/resume' and paths[-1] == '/gw',
                f'{len(paths)} attempts after the drop, to {sorted(set(paths))}, {len(delays)} backoffs',
            )


async def fallback_without_query():
    async def on_connection(server, conn):
        await conn.hello()
        await next_login(conn)
        if conn.number == 1:
            await conn.ready(server)
            server.resume_status = 503
            await conn.send(RECONNECT)
        else:
            # IDENTIFY asks for payload compression, which applies if the URL asks for no transport compression
            payload = json.dumps({'op': DISPATCH, 'd': server.ready_payload(), 't': 'READY', 's': 1})
            if 'compress' in conn.query:
                await conn.ws.send_str(payload)
            else:
                await conn.ws.send_bytes(zlib.compress(payload.encode()))
        await conn.read_forever()

    backoff(0.01)
    async with FakeDiscord(on_connection) as server:
        client = make_client()
        async with running(client) as task:
            await reached(lambda: len(server.connections) >= 2, 'fell back to the default gateway')
            ended = await outcome(task, 1)
            first, second = server.connections[:2]
            return verdict(
                'compress' in first.query and not second.query,
                second.query == first.query and ended == 'running' and client.is_ready(),
                f'query first {first.query}, fallback {second.query}; connect(): {ended}',
            )


async def invalid_seq_loop():
    # 4007: "The sequence sent when resuming the session was invalid. Reconnect and start a new session."
    async def on_connection(server, conn):
        await conn.hello()
        op = await next_login(conn)
        if op == IDENTIFY:
            await conn.ready(server)
            await asyncio.sleep(0.05)
            if conn.number == 1:
                return await conn.ws.close(code=4000)
            await conn.read_forever()
        await conn.ws.close(code=4007)

    backoff(0.01)
    async with FakeDiscord(on_connection) as server:
        client = make_client()
        async with running(client):
            resumes, identifies = await logins_after_drop(server)
            return verdict(
                resumes >= 18 and not identifies,
                resumes == 1 and identifies == 1,
                f'after the drop: {resumes} RESUMEs, {identifies} IDENTIFYs',
            )


async def logins_after_drop(server):
    """How often the client sent RESUME and IDENTIFY after its first connection, until it starts a new session."""
    later = lambda op: sum(bool(c.ops(op)) for c in server.connections[1:])
    await reached(lambda: later(RESUME) >= 19 or later(IDENTIFY), 'started a new session or resumed 19 times', 15)
    return later(RESUME), later(IDENTIFY)


async def reconnect_without_backoff():
    async def on_connection(server, conn):
        await conn.hello()
        op = await next_login(conn)
        if op == IDENTIFY:
            await conn.ready(server)
        await conn.ws.close(code=4000)

    delays = backoff(1.0)
    async with FakeDiscord(on_connection) as server:
        client = make_client()
        async with running(client):
            await reached(lambda: len(server.connections) > 1, 'connected again')
            before = len(server.connections)
            await asyncio.sleep(2)
            count = len(server.connections) - before
            # With a pause of 1 s after each failure there are at most 3
            return verdict(
                count > 5 and not delays,
                1 <= count <= 3 and delays,
                f'{count} connections in 2 s, {len(delays)} backoffs',
            )


async def close_during_backoff():
    async def on_connection(server, conn):
        await normal(server, conn)

    delays = backoff(1000.0)  # the real delay reaches 1024 s
    async with FakeDiscord(on_connection):
        client = make_client()
        await client.login('token')
        DiscordWebSocket.DEFAULT_GATEWAY = DiscordWebSocket.DEFAULT_GATEWAY.with_path('/nothing')
        task = asyncio.create_task(client.connect())
        await reached(lambda: delays, 'in a pause between attempts')
        await client.close()
        ended = await outcome(task, 1.5)
        task.cancel()
        return verdict(ended == 'running', ended == 'returned', f'connect() 1.5 s after close() finished: {ended}')


async def close_code():
    async def on_connection(server, conn):
        await normal(server, conn)

    async with FakeDiscord(on_connection) as server:
        client = make_client()
        async with running(client) as task:
            await client_ready(client)
            await asyncio.sleep(0.1)
            await client.close()
            ended = await outcome(task)
            conn = server.connections[0]
            await reached(lambda: conn.ws.close_code is not None, 'closed the connection')
            return verdict(
                conn.ws.close_code != 1000,
                conn.ws.close_code == 1000 and ended == 'returned',
                f'close() asked for 1000, Discord received {conn.ws.close_code}; connect(): {ended}',
            )


async def client_ready(client):
    await reached(client.is_ready, 'ready', 10)


class SlowVoice:
    async def disconnect(self, *, force):
        await asyncio.sleep(0.5)


async def close_times_out(client):
    try:
        await asyncio.wait_for(client.close(), 0.1)
    except asyncio.TimeoutError:
        return
    raise AssertionError('close() was done before the timeout could cancel it')


async def cancelled_close():
    async def on_connection(server, conn):
        await normal(server, conn)

    async with FakeDiscord(on_connection):
        client = make_client()
        async with running(client) as task:
            await client_ready(client)
            client._connection._voice_clients[1] = SlowVoice()
            await close_times_out(client)
            ended = await outcome(task, 1.5)
            second = await outcome(asyncio.ensure_future(client.close()), 1)
            return verdict(
                ended == 'running' and client.ws.open,
                ended == 'returned' and not client.ws.open and second == 'returned',
                f'is_closed()={client.is_closed()}, socket open={client.ws.open}, connect(): {ended}, second close(): {second}',
            )


async def cancelled_close_hits_other_callers():
    async def on_connection(server, conn):
        await normal(server, conn)

    async with FakeDiscord(on_connection):
        client = make_client()
        async with running(client):
            await client_ready(client)
            client._connection._voice_clients[1] = SlowVoice()
            first = asyncio.ensure_future(client.close())
            await asyncio.sleep(0)
            second = asyncio.ensure_future(client.close())
            await asyncio.sleep(0.1)
            first.cancel()
            ended = await outcome(second, 2)
            await reached(first.cancelled, 'rid of the first close() caller')
            return verdict(
                ended == 'cancelled',
                ended == 'returned',
                f'another close() caller, never cancelled itself, ended: {ended}',
            )


async def close_step_raises():
    class Translator(app_commands.Translator):
        async def translate(self, string, locale, context):
            return None

        async def unload(self):
            raise ValueError('unload failed')

    async def on_connection(server, conn):
        await normal(server, conn)

    async with FakeDiscord(on_connection):
        client = make_client()
        tree = app_commands.CommandTree(client)
        async with running(client) as task:
            await client_ready(client)
            await tree.set_translator(Translator())
            first = await outcome(asyncio.ensure_future(client.close()), 1)
            second = await outcome(asyncio.ensure_future(client.close()), 1)
            ended = await outcome(task, 1)
            raised = first == 'ValueError: unload failed'
            return verdict(
                raised and ended == 'running' and client.ws.open,
                raised and ended == 'returned' and not client.ws.open,
                f'close(): {first}; again: {second}; is_closed()={client.is_closed()}, socket open={client.ws.open}, connect(): {ended}',
            )


async def dispatch_after_close():
    pauses = []

    class Listening(discord.Client):
        async def on_disconnect(self):
            pass

        async def before_identify_hook(self, shard_id, *, initial=False):
            pauses.append(shard_id)
            await super().before_identify_hook(shard_id, initial=initial)  # 5 s, but not for the first login

    async def on_connection(server, conn):
        await conn.hello()
        await next_login(conn)
        await conn.ready(server)
        await asyncio.sleep(0.2)
        await conn.send(INVALID, False)
        await conn.read_forever()

    async with FakeDiscord(on_connection):
        client = make_client(Listening)
        async with running(client) as task:
            await reached(lambda: len(pauses) == 2, 'in the pause before the second IDENTIFY', 10)
            await asyncio.sleep(0.2)
            await client.close()
            ended = await outcome(task, 8)
            return verdict(ended.startswith('AttributeError'), ended == 'returned', f'connect() after close(): {ended}')


async def dispatch_after_close_while_polling():
    class Listening(NoWaitClient):
        async def on_disconnect(self):
            pass

    async def on_connection(server, conn):
        await normal(server, conn)

    async with FakeDiscord(on_connection):
        client = make_client(Listening)
        async with running(client) as task:
            await client_ready(client)
            await asyncio.sleep(0.1)
            await client.close()
            ended = await outcome(task, 3)
            return verdict(ended.startswith('AttributeError'), ended == 'returned', f'connect() after close(): {ended}')


class SlowHook(discord.Client):
    async def before_identify_hook(self, shard_id, *, initial=False):
        await asyncio.sleep(3600)


async def orphan_connection():
    # connect() gives up on an attempt after 60 s. Shortened to 1 s here.
    wait_for = asyncio.wait_for
    asyncio.wait_for = lambda coro, timeout: wait_for(coro, 1 if timeout == 60.0 else timeout)
    delays = backoff(1000.0)

    async def on_connection(server, conn):
        await conn.hello(0.2)
        await conn.read_forever()

    async with FakeDiscord(on_connection) as server:
        client = make_client(SlowHook)
        async with running(client):
            await reached(lambda: delays, 'in the pause after the attempt was given up')
            conn = server.connections[0]
            await asyncio.sleep(0.5)
            before = len(conn.ops(HEARTBEAT))
            await asyncio.sleep(1)
            after = len(conn.ops(HEARTBEAT))
            return verdict(
                after > before and client.ws is None,
                before == after > 0 and conn.ws.closed and not heartbeat_threads(),
                f'after the attempt was given up: client.ws={client.ws}, {len(heartbeat_threads())} heartbeat thread, '
                f'{after - before} more heartbeats in 1 s, socket closed={conn.ws.closed}',
            )


async def orphan_thread_after_close():
    async def on_connection(server, conn):
        await conn.hello()
        await conn.read_forever()

    async with FakeDiscord(on_connection):
        client = make_client(SlowHook)
        task = asyncio.create_task(client.start('token'))
        await reached(heartbeat_threads, 'connected far enough to have a heartbeat thread')
        task.cancel()
        ended = await outcome(task)
        await client.close()
        await asyncio.sleep(1)
        threads = heartbeat_threads()
        return verdict(
            ended == 'cancelled' and threads,
            ended == 'cancelled' and not threads,
            f'connect(): {ended}, close() is done, heartbeat threads alive 1 s later: {len(threads)}',
        )


async def orphan_after_failed_reply():
    # Discord asks for a heartbeat and the connection is lost before the answer: the send raises out of poll_event
    async def on_connection(server, conn):
        await normal(server, conn)

    backoff(0.01)
    async with FakeDiscord(on_connection):
        client = make_client()
        async with running(client):
            await client_ready(client)
            old, thread, failures = client.ws, client.ws._keep_alive, []
            send = old.socket.send_str

            async def failing(data):
                try:
                    await send(data)
                except Exception as exc:
                    failures.append(type(exc).__name__)
                    raise

            old.socket.send_str = failing
            old.socket._response.connection.transport.close()
            old.socket._reader.feed_data(aiohttp.WSMessage(aiohttp.WSMsgType.TEXT, '{"op": 1, "d": null}', None), 0)
            await reached(lambda: client.ws is not old, 'on a new websocket')
            await reached(lambda: failures, 'unable to send the reply', 0)
            await asyncio.sleep(1)
            alive = thread.is_alive()
            return verdict(
                alive,
                not alive,
                f'the reply raised {failures}, the client has a new websocket; old heartbeat thread alive 1 s later: {alive}',
            )


async def heartbeat_request_rate_limited():
    async def on_connection(server, conn):
        await conn.hello()
        await next_login(conn)
        await conn.ready(server)
        reader = asyncio.ensure_future(conn.read_forever())
        await server.go.wait()
        server.before = len(conn.ops(HEARTBEAT))
        await conn.send(HEARTBEAT)
        await conn.send(DISPATCH, {}, t='SOMETHING', s=2)
        await reader

    async with FakeDiscord(on_connection) as server:
        server.go = asyncio.Event()
        client = make_client()
        async with running(client):
            await client_ready(client)
            await asyncio.sleep(0.1)
            sent = 0
            while not client.ws.is_ratelimited() and sent < 200:
                await client.ws.voice_state(1, None)
                sent += 1
            await reached(client.ws.is_ratelimited, 'rate limited', 0)
            server.go.set()
            await asyncio.sleep(1.5)
            replies = len(server.connections[0].ops(HEARTBEAT)) - server.before
            return verdict(
                replies == 0 and client.ws.sequence == 1,
                replies == 1 and client.ws.sequence == 2,
                f'after {sent} sends: {replies} replies to a heartbeat request in 1.5 s, '
                f'and the next event was {"not " if client.ws.sequence == 1 else ""}read',
            )


async def heartbeat_thread_outlives_loop():
    class Socket:
        HEARTBEAT = 1
        sequence = None
        _max_heartbeat_timeout = 60.0
        thread_id = threading.get_ident()

        async def send_heartbeat(self, data):
            pass

    ws = Socket()
    ws.loop = asyncio.new_event_loop()
    handler = KeepAliveHandler(ws=ws, interval=0.05, shard_id=None)
    handler.start()
    await asyncio.sleep(0.3)  # the thread has scheduled a heartbeat; the loop ends before running it
    await reached(lambda: handler.is_alive() and ws.loop._ready, 'waiting for a heartbeat', 0)
    handler.stop()
    ws.loop.close()
    await asyncio.sleep(10.5)  # it waits 10 s at a time
    alive = handler.is_alive()
    return verdict(alive, not alive, f'10 s after stop() and loop.close(): thread alive={alive}')


async def reopen():
    async def on_connection(server, conn):
        await normal(server, conn)

    async with FakeDiscord(on_connection):
        client = make_client()
        task = asyncio.create_task(client.start('token'))
        await client_ready(client)
        await client.close()
        await outcome(task)
        client.clear()
        async with running(client) as task:
            await until(lambda: task.done() or client.is_ready())
            ended, ready = await outcome(task, 0.5), client.is_ready()
            return verdict(
                ended == 'RuntimeError: Session is closed',
                ended == 'running' and ready,
                f'start() after close() and clear(): {ended}, is_ready()={ready}',
            )


def fix_connector():
    """The fix for ``reopen``, so that a library without it gets to what is behind it."""
    clear = HTTPClient.clear

    def fixed(self):
        clear(self)
        self.connector = discord.utils.MISSING

    HTTPClient.clear = fixed


async def reopen_without_loop():
    fix_connector()

    async def on_connection(server, conn):
        await conn.hello(0.2)
        await next_login(conn)
        await conn.ready(server)
        await conn.read_forever()

    errors = []
    threading.excepthook = lambda args: errors.append(repr(args.exc_value))
    async with FakeDiscord(on_connection) as server:
        client = make_client()
        task = asyncio.create_task(client.start('token'))
        await client_ready(client)
        await client.close()
        await outcome(task)
        client.clear()
        async with running(client) as task:
            await reached(lambda: len(server.connections) == 2, 'connected again')
            await asyncio.sleep(1.5)
            beats = len(server.connections[1].ops(HEARTBEAT))
            return verdict(
                beats <= 1 and errors,
                beats > 2 and not errors,
                f'heartbeats in 1.5 s at a 0.2 s interval: {beats}; thread died with {errors}',
            )


async def reopen_resumes_old_session():
    fix_connector()

    async def on_connection(server, conn):
        await normal(server, conn)

    backoff(0.01)
    async with FakeDiscord(on_connection) as server:
        client = make_client()
        async with client:
            task = asyncio.create_task(client.start('token'))
            await client_ready(client)
            await client.close()
            await outcome(task)
        client.clear()
        async with client:
            real, failures = client.http.ws_connect, [aiohttp.ClientConnectionError('no network')]

            async def flaky(url, **kwargs):
                if failures:
                    raise failures.pop()
                return await real(url, **kwargs)

            client.http.ws_connect = flaky
            async with running(client):
                await reached(lambda: len(server.connections) == 2 and not failures, 'connected after the failed attempt')
                ready = await until(client.is_ready, 2)
                conn = server.connections[1]
                resumes, identifies = len(conn.ops(RESUME)), len(conn.ops(IDENTIFY))
                return verdict(
                    resumes and not identifies and not ready,
                    identifies and not resumes and ready,
                    f'reopened client sent {resumes} RESUME, {identifies} IDENTIFY; is_ready() after 2 s: {ready}',
                )


async def old_loop_survives_clear():
    fix_connector()

    class Slow(discord.Client):
        hold = True
        held = False

        async def before_identify_hook(self, shard_id, *, initial=False):
            if self.hold:
                self.held = True
                await asyncio.sleep(0.5)

    async def on_connection(server, conn):
        await normal(server, conn)

    backoff(0.01)
    async with FakeDiscord(on_connection) as server:
        client = make_client(Slow)
        async with client:
            old = asyncio.create_task(client.start('token'))
            await reached(lambda: client.held, 'about to log in')
            await client.close()
        client.clear()
        client.hold = False
        async with client:
            async with running(client) as new:
                await asyncio.sleep(2)
                live = live_connections(server)
                state = await outcome(old, 0.1), await outcome(new, 0.1)
                old.cancel()
                return verdict(
                    len(live) == 2,
                    len(live) == 1 and state == ('returned', 'running'),
                    f'{len(live)} live logged-in connections for one client; old and new connect(): {state}',
                )


class Sharded(discord.AutoShardedClient):
    async def before_identify_hook(self, shard_id, *, initial=False):
        pass


async def refused_resumes(code, client):
    # Discord ends the connection, then answers each RESUME with this code
    async def on_connection(server, conn):
        await conn.hello()
        op = await next_login(conn)
        if op == RESUME:
            return await conn.ws.close(code=code)
        await conn.ready(server)
        if conn.number == 1:
            await asyncio.sleep(0.05)
            return await conn.ws.close(code=4000)
        await conn.read_forever()

    backoff(0.01)
    async with FakeDiscord(on_connection) as server:
        async with running(client):
            resumes, identifies = await logins_after_drop(server)
            return verdict(
                resumes >= 18 and not identifies,
                resumes == 1 and identifies == 1,
                f'{code}: {resumes} RESUMEs, {identifies} IDENTIFYs after the drop',
            )


async def expired_session_loop():
    # 4009: "Your session timed out. Reconnect and start a new one."
    return await refused_resumes(4009, make_client())


async def expired_session_loop_sharded():
    return await refused_resumes(4009, make_client(Sharded, shard_count=1))


async def cleanup_calls_close():
    class Translator(app_commands.Translator):
        async def translate(self, string, locale, context):
            return None

        async def unload(self):
            unloaded.append(1)
            await client.close()

    unloaded = []
    async with FakeDiscord(normal):
        client = make_client()
        tree = app_commands.CommandTree(client)
        async with running(client) as task:
            await client_ready(client)
            await tree.set_translator(Translator())
            closed = await outcome(asyncio.ensure_future(client.close()), 1)
            ended = await outcome(task, 1)
            if closed == 'running':
                client._closing_task.cancel()  # it waits for itself
            await reached(lambda: unloaded, 'at the cleanup', 0)
            return verdict(
                closed == 'running' or 'cannot await on itself' in closed,
                closed == ended == 'returned' and not client.ws.open,
                f'close(): {closed}, socket open={client.ws.open}, connect(): {ended}',
            )


async def privileged_intents_leave_client_open():
    async def on_connection(server, conn):
        await conn.hello()
        await next_login(conn)
        await conn.ws.close(code=4014)

    async with FakeDiscord(on_connection):
        client = make_client()
        task = asyncio.create_task(client.start('token'))
        ended = await outcome(task)
        session = client.http._HTTPClient__session
        result = f'connect(): {ended[:26]}, is_closed()={client.is_closed()}, HTTP session closed={session.closed}'
        refused, closed = ended.startswith('PrivilegedIntentsRequired'), client.is_closed() and session.closed
        await client.close()
        return verdict(refused and not closed, refused and closed, result)


async def lose_connection(how, client):
    """With reconnect=False: log in, then lose the connection, or be asked to reconnect."""
    timeouts = []

    class Timeouts(logging.Handler):
        def emit(self, record):
            # What the task that reads events and the heartbeat thread log when Discord has been silent for too long
            if 'Timed out receiving packet' in record.msg or 'has stopped responding' in record.msg:
                timeouts.append(record.msg)

    async def on_connection(server, conn):
        silent = how == 'silence' and conn.number == 1
        # The heartbeat thread looks for a timeout once per interval, so a long interval would hide it
        await conn.hello(0.2 if silent else 41.25)
        if await next_login(conn) == IDENTIFY:
            await conn.ready(server)
        if conn.number == 1:
            await asyncio.sleep(0.1)
            if how == 'close code':
                return await conn.ws.close(code=4000)
            if how == 'network':
                return conn.ws._req.transport.abort()
            if how == 'RECONNECT':
                await conn.send(RECONNECT)
            if how == 'INVALID_SESSION':
                await conn.send(INVALID, False)
        if silent:
            return await asyncio.sleep(3600)  # doesn't acknowledge heartbeats either
        await conn.read_forever()

    gateway_log, handler = logging.getLogger('discord.gateway'), Timeouts()
    gateway_log.setLevel(logging.DEBUG)
    gateway_log.addHandler(handler)
    async with FakeDiscord(on_connection) as server:
        task = asyncio.create_task(client.start('token', reconnect=False))
        await reached(lambda: task.done() or len(server.connections) > 1, 'done with the first connection')
        ended = await outcome(task, 0.2)
        count, closed = len(server.connections), client.is_closed()
        await client.close()
        await asyncio.wait([task], timeout=5)
    gateway_log.removeHandler(handler)
    if how == 'silence':
        await reached(lambda: timeouts, 'at the timeout', 0)
    return (
        count == 2 and ended == 'running' and not closed,
        count == 1 and ended.startswith('ConnectionClosed') and closed,
        f'{how}: {count} connections, connect(): {ended}, is_closed()={closed}',
    )


async def reconnect_false_after_loss():
    results = [
        verdict(*await lose_connection('close code', make_client())),
        verdict(*await lose_connection('network', make_client())),
        verdict(*await lose_connection('silence', make_client(heartbeat_timeout=0.5))),
    ]
    return any(bug for bug, _ in results), '; '.join(text for _, text in results)


async def reconnect_false_after_loss_sharded():
    return verdict(*await lose_connection('close code', make_client(Sharded, shard_count=1)))


async def reconnect_false_follows_discord():
    # Deliberate: only a loss counts as a failure
    results = []
    for how in ('RECONNECT', 'INVALID_SESSION'):
        reconnected, ended, text = await lose_connection(how, make_client())
        results.append(verdict(ended, reconnected, text))
    return any(bug for bug, _ in results), '; '.join(text for _, text in results)


async def close_called_twice():
    class Counting(NoWaitClient):
        calls = 0

        async def on_ready(self):
            await self.close()

        async def close(self):
            self.calls += 1
            await super().close()

    async with FakeDiscord(normal):
        client = make_client(Counting)
        await asyncio.to_thread(client.run, 'token', reconnect=False, log_handler=None)
        return verdict(
            client.calls > 1, client.calls == 1, f'the bot closed itself once, its close() ran {client.calls} times'
        )


async def reopened_under_a_held_hook(hook, *, reconnect=True, listener=False, base=NoWaitClient):
    """close(), clear() and start() while a hook of the first start() is suspended. Then let the hook go on."""
    fix_connector()
    held, release = asyncio.Event(), asyncio.Event()

    class Holding(base):
        hold = True
        late = 0

        async def pause(self, name):
            if self.hold and name == hook:
                self.hold = False
                held.set()
                await release.wait()

        async def setup_hook(self):
            await self.pause('setup_hook')

        async def before_identify_hook(self, shard_id, *, initial=False):
            await self.pause('before_identify_hook')

    if listener:

        async def on_disconnect(self):
            if not self.is_closed():
                self.late += 1
                await self.close()

        Holding.on_disconnect = on_disconnect

    backoff(0.01)
    async with FakeDiscord(normal) as server:
        client = make_client(Holding)
        async with client:
            old = asyncio.create_task(client.start('token', reconnect=reconnect))
            await reached(held.is_set, f'in {hook}')
            await client.close()
        client.clear()
        async with client:
            async with running(client) as new:
                await client_ready(client)
                release.set()
                old_ended = await outcome(old, 1)
                live = live_connections(server)
                new_ended = await outcome(new, 0.1)
                old.cancel()
                return verdict(
                    len(live) == 2 or new_ended == 'returned',
                    len(live) == 1 and new_ended == 'running' and old_ended != 'running' and not client.late,
                    f'{len(live)} live connections, late events {client.late}, old start(): {old_ended}, new start(): {new_ended}',
                )


async def setup_hook_outlives_clear():
    return await reopened_under_a_held_hook('setup_hook')


async def identify_hook_outlives_clear():
    return await reopened_under_a_held_hook('before_identify_hook', listener=True)


async def identify_hook_outlives_clear_without_reconnect():
    return await reopened_under_a_held_hook('before_identify_hook', reconnect=False)


async def fallback_dropped_before_ready():
    # Deliberate: always try the session we have first. Discord invalidates it if it is gone.
    async def on_connection(server, conn):
        await conn.hello()
        await next_login(conn)
        if conn.number == 1:
            await conn.ready(server)
            server.resume_status = 503
            return await conn.send(RECONNECT) or await conn.read_forever()
        if conn.number == 2:
            return await conn.ws.close(code=4000)
        await conn.read_forever()

    backoff(0.01)
    async with FakeDiscord(on_connection) as server:
        async with running(make_client()):
            await reached(lambda: len(server.connections) >= 3 and logged_in(server.connections[2]), 'on its third login')
            third = server.connections[2]
            session = third.ops(RESUME)[0]['session_id'] if third.ops(RESUME) else None
            return verdict(
                session != 'session-1',
                session == 'session-1',
                f'after a fallback IDENTIFY without READY, the client resumes {session}',
            )


async def resume_url_forgotten():
    async def on_connection(server, conn):
        await conn.hello()
        op = await next_login(conn)
        if conn.number == 1:
            await conn.ready(server)
            server.resume_status = 503
            await conn.send(RECONNECT)
        elif conn.number == 2:
            server.resume_status = None
            return await conn.ws.close(code=4000)
        elif op == RESUME:
            await conn.send(DISPATCH, {}, t='RESUMED', s=2)
            if conn.number == 3:
                await conn.send(RECONNECT)
        await conn.read_forever()

    backoff(0.01)
    async with FakeDiscord(on_connection) as server:
        client = make_client()
        async with running(client):
            await reached(
                lambda: len(server.connections) >= 4 and logged_in(server.connections[3]), 'on its fourth login', 10
            )
            await reached(lambda: client.dials[1].path == '/resume', 'refused at the resume URL', 0)
            fourth, paths = server.connections[3], [c.path for c in server.connections]
            return verdict(
                fourth.ops(RESUME) and fourth.path == '/gw',
                fourth.ops(RESUME) and fourth.path == '/resume',
                f'the resume URL answers 503 once, and the fallback is dropped; ws paths: {paths}',
            )


async def waiter_from_before_close():
    fix_connector()
    async with FakeDiscord(normal):
        client = make_client()
        async with client:
            task = asyncio.create_task(client.start('token'))
            await asyncio.sleep(0)
            waiter = asyncio.create_task(client.wait_until_ready())
            await asyncio.sleep(0)
            await client.close()
            await outcome(task)
        await reached(lambda: not waiter.done(), 'waiting to be ready', 0)
        client.clear()
        async with client:
            async with running(client):
                await client_ready(client)
                ended = await outcome(waiter, 0.2)
                waiter.cancel()
                return verdict(
                    ended == 'running',
                    ended == 'returned',
                    f'the reopened client is ready, the old wait_until_ready() is {ended}',
                )


async def reopened_while_closing(*, timed_out):
    """clear() and start() while the closing still runs, because disconnecting voice takes 0.5 s."""
    fix_connector()
    backoff(0.05)
    async with FakeDiscord(normal) as server:
        client = make_client()
        old = asyncio.create_task(client.start('token'))
        await client_ready(client)
        client._connection._voice_clients[1] = SlowVoice()
        if timed_out:
            await close_times_out(client)
        else:
            closing = asyncio.create_task(client.close())
            await asyncio.sleep(0.1)
        try:
            client.clear()
            refused = None
        except discord.ClientException as exc:
            refused = exc
            await client.close()
            client.clear()
        new = asyncio.create_task(client.start('token'))
        await asyncio.sleep(1.5)
        live, session = len(live_connections(server)), client.http._HTTPClient__session
        broken = session.closed or client.loop is discord.utils.MISSING
        result = (
            f'clear() raised {refused!r}; 1.5 s after reopening: is_closed()={client.is_closed()}, is_ready()={client.is_ready()}, '
            f'HTTP session closed={session.closed}, loop={type(client.loop).__name__}, {live} live connections, '
            f'old start(): {(await outcome(old, 0.1))[:60]}, new start(): {(await outcome(new, 0.1))[:60]}'
        )
        if not timed_out:
            await closing
        works = live == 1 and not broken and client.is_ready()
        return verdict(refused is None and not works, refused is not None and works, result)


async def clear_after_close_timed_out():
    return await reopened_while_closing(timed_out=True)


async def clear_while_closing():
    return await reopened_while_closing(timed_out=False)


async def login_outlives_clear():
    # As setup_hook_outlives_clear, with login() and connect() instead of start()
    class TwoSteps(NoWaitClient):
        async def start(self, token, *, reconnect=True):
            await self.login(token)
            await self.connect(reconnect=reconnect)

    return await reopened_under_a_held_hook('setup_hook', base=TwoSteps)


async def dispatched_from_thread(run):
    where = []

    class Listening(NoWaitClient):
        async def on_song_end(self):
            where.append((threading.current_thread() is main, asyncio.get_running_loop() is loop))

    main, loop, errors = threading.current_thread(), asyncio.get_running_loop(), []
    async with FakeDiscord(normal):
        client = make_client(Listening)
        async with running(client):
            await client_ready(client)

            def in_thread():
                try:
                    run(client)
                except Exception as exc:
                    errors.append(repr(exc))

            await asyncio.to_thread(in_thread)
            await until(lambda: where, 1)
            right = where == [(True, True)]
            return verdict(
                errors or (where and not right),
                right and not errors,
                f"handler ran in the client's (thread, loop): {where}, dispatch() raised {errors}",
            )


async def dispatch_from_thread():
    # For example the `after` callback of VoiceClient.play
    return await dispatched_from_thread(lambda client: client.dispatch('song_end'))


async def dispatch_from_other_loop():
    # For example a web server that runs next to the bot
    def run(client):
        async def web():
            client.dispatch('song_end')
            await asyncio.sleep(0.2)

        asyncio.run(web())

    return await dispatched_from_thread(run)


async def own_connector_after_reopening():
    async with FakeDiscord(normal):
        mine, second = aiohttp.TCPConnector(limit=7), aiohttp.TCPConnector(limit=8)
        client = make_client(connector=mine)
        task = asyncio.create_task(client.start('token'))
        await client_ready(client)
        used = client.http.connector is mine
        await client.close()
        await outcome(task)
        client.clear()
        async with client:
            reopened = await outcome(asyncio.create_task(client.start('token')), 1)
            client.http.connector = second
            async with running(client):
                ready = await until(client.is_ready, 2)
                kept = client.http.connector is second
        return verdict(
            not used or reopened == 'running' or not kept,
            used and reopened.startswith('RuntimeError') and ready and kept,
            f'reopened with the closed connector: {reopened}; with a new one: ready={ready}, still in use={kept}',
        )


async def clear_while_connected():
    # clear() on a client that was never closed only empties the cache
    class Listening(NoWaitClient):
        seen = []

        async def on_resumed(self):
            self.seen.append('resumed')

    async def on_connection(server, conn):
        await conn.hello()
        if await next_login(conn) == RESUME:
            await conn.send(DISPATCH, {}, t='RESUMED', s=2)
        else:
            await conn.ready(server)
            await server.go.wait()
            await conn.send(RECONNECT)
        await conn.read_forever()

    backoff(0.01)
    async with FakeDiscord(on_connection) as server:
        server.go = asyncio.Event()
        client = make_client(Listening)
        async with running(client) as task:
            await client_ready(client)
            client.clear()
            has_socket = client.ws is not None
            server.go.set()
            resumed = await until(lambda: client.seen, 2)
            ended = await outcome(task, 0.1)
            return verdict(
                not has_socket or ended == 'returned',
                has_socket and resumed and ended == 'running',
                f'after clear(): client.ws is set={has_socket}, on_resumed after a RECONNECT={resumed}, connect(): {ended}',
            )


async def restarts(client, *, enter=False, cancel=False):
    """start(), closed by another task, then clear(), three times. What each round ended with."""
    seen = []

    async def closed_soon():
        await client_ready(client)
        await asyncio.sleep(0.1)
        if cancel:
            start.cancel()
            await asyncio.wait([start])
        await client.close()

    async def rounds():
        nonlocal start
        for _ in range(3):
            client.http.connector = aiohttp.TCPConnector(limit=0)  # ReopenClosedConnector is another case
            start = asyncio.create_task(client.start('token'))
            closing = asyncio.create_task(closed_soon())
            try:
                await start
                ended = 'returned'
            except asyncio.CancelledError:
                ended = 'cancelled'
            if cancel:
                await closing
            seen.append((ended, client.is_closed()))
            client.clear()  # at once, with no other await after start()
            await closing

    start = None
    if enter:
        async with client:
            await rounds()
    else:
        await rounds()
    await client.close()
    return seen


async def restart_loop():
    ready = []

    class Listening(NoWaitClient):
        async def on_ready(self):
            ready.append(self.is_closed())

    async with FakeDiscord(normal):
        result = await asyncio.wait_for(restarts(make_client(Listening)), 30)
        returned = result == [('returned', True)] * 3
        return verdict(
            returned and len(ready) < 3,
            returned and ready == [False] * 3,
            f'on_ready ran {len(ready)} times in 3 rounds; rounds: {result}',
        )


async def sharded_restart(**options):
    async with FakeDiscord(normal) as server:
        client = make_client(Sharded, shard_count=1)
        result = await asyncio.wait_for(restarts(client, **options), 30)
        good = result == [('cancelled' if options.get('cancel') else 'returned', True)] * 3 and len(server.connections) == 3
        return verdict(
            not good,
            good,
            f'{len(server.connections)} connections; rounds: {result}',
        )


async def sharded_restart_loop():
    results = [await sharded_restart(), await sharded_restart(enter=True)]
    return any(bug for bug, _ in results), '; '.join(text for _, text in results)


async def sharded_restart_after_cancelled_start():
    # Closing leaves a "clean close" item in the shard queue that a cancelled start() never takes
    return await sharded_restart(cancel=True)


async def sharded_reopened(action):
    """close() and clear() on a sharded client, then ``action``. Then whether it still connects."""
    async with FakeDiscord(normal):
        client = make_client(Sharded, shard_count=1)
        task = asyncio.create_task(client.start('token'))
        await client_ready(client)
        await client.close()
        await outcome(task)
        client.clear()
        return await outcome(asyncio.ensure_future(action(client)), 2)


async def sharded_close_after_clear():
    async def close_twice(client):
        await client.close()
        await client.close()

    ended = await sharded_reopened(close_twice)
    return verdict(
        ended == 'running' or ended.startswith('AttributeError'),
        ended == 'returned',
        f'close() after close() and clear(): {ended}',
    )


async def sharded_dispatch_after_clear():
    handled = []

    async def dispatch(client):
        async def on_song_end():
            handled.append(1)

        client.on_song_end = on_song_end
        client.dispatch('song_end')
        await asyncio.sleep(0.1)

    ended = await sharded_reopened(dispatch)
    return verdict(
        not handled and (ended == 'returned' or ended.startswith('AttributeError')),
        handled and ended == 'returned',
        f'dispatch() between clear() and start(): {ended}, handled={bool(handled)}',
    )


async def close_from_everywhere():
    """start() ends, and the client is closed by then, wherever close() was called."""

    def closing_in(name, how):
        async def hook(self, *args, **kwargs):
            if how == 'await':
                await self.close()
            else:
                self.other = asyncio.create_task(self.close())

        return type(f'{name}_{how}', (NoWaitClient,), {name: hook})

    class Override(NoWaitClient):
        async def on_ready(self):
            await self.close()

        async def close(self):
            await super().close()
            await asyncio.sleep(0.05)

    hooks = ('setup_hook', 'before_identify_hook', 'on_connect', 'on_ready')
    classes = [closing_in(name, how) for name in hooks for how in ('await', 'task')] + [Override]
    results = {}
    for cls in classes:
        async with FakeDiscord(normal):
            client = make_client(cls)
            results[cls.__name__] = await outcome(asyncio.create_task(client.start('token')), 15), client.is_closed()
    bad = {name: result for name, result in results.items() if result != ('returned', True)}
    return verdict(
        any(result in (('running', True), ('returned', False)) for result in bad.values()),
        not bad,
        f'{len(results)} places, of which start() did not return: {bad}',
    )


async def cancel_while_closing():
    # start() is between attempts, and disconnecting voice takes a minute
    class Slow(SlowVoice):
        async def disconnect(self, *, force):
            await asyncio.sleep(60)

    delays = backoff(30)
    async with FakeDiscord(normal):
        client = make_client()

        async def fails(url, **kwargs):
            raise aiohttp.ClientConnectionError('no network')

        client.http.ws_connect = fails
        task = asyncio.create_task(client.start('token'))
        await reached(lambda: delays, 'in a pause between attempts')
        client._connection._voice_clients[1] = Slow()
        closing = asyncio.create_task(client.close())
        await asyncio.sleep(0.2)
        before = await outcome(task, 0.1)
        task.cancel()
        after = await outcome(task, 0.5)
        await reached(lambda: not closing.done(), 'still closing', 0)
        return verdict(
            after == 'running',
            after in ('cancelled', 'returned'),
            f'start() while closing: {before}; after cancelling it: {after}',
        )


async def cancelled_attempt_with_silent_server():
    entered = asyncio.Event()

    class Hook(discord.Client):
        async def before_identify_hook(self, shard_id, *, initial=False):
            entered.set()
            await asyncio.sleep(3600)

    async def on_connection(server, conn):
        await conn.hello()
        await server.go.wait()  # reads nothing before that
        msg = await conn.ws.receive()
        while msg.type is aiohttp.WSMsgType.TEXT:
            msg = await conn.ws.receive()
        server.got = msg.data

    async with FakeDiscord(on_connection) as server:
        server.go, server.got = asyncio.Event(), None
        client = make_client(Hook)
        task = asyncio.create_task(client.start('token'))
        await reached(entered.is_set, 'about to log in')
        task.cancel()
        ended = await outcome(task, 2)
        server.go.set()
        await asyncio.sleep(0.3)
        return verdict(
            ended == 'running',
            ended == 'cancelled',
            f'2 s after cancelling: {ended}; close code that the server got: {server.got}',
        )


async def discord_closed_for_good(code):
    """Discord closes with this code, and the connection is already going down when the client reads that."""

    async def on_connection(server, conn):
        await conn.hello()
        await next_login(conn)
        await conn.ready(server)
        if conn.number == 1:
            await server.go.wait()
            return await conn.ws.close(code=code)
        await conn.read_forever()

    # With TLS, the end of the stream can arrive together with the close frame. Without, it needs help.
    receive, ended_early = DiscordClientWebSocketResponse.receive, []

    async def ending(self, *args, **kwargs):
        msg = await receive(self, *args, **kwargs)
        if msg.type is aiohttp.WSMsgType.CLOSE and msg.data == code:
            self._response.connection.transport.close()
            ended_early.append(code)
        return msg

    DiscordClientWebSocketResponse.receive = ending
    backoff(0.01)
    async with FakeDiscord(on_connection) as server:
        server.go = asyncio.Event()
        client = make_client()
        async with running(client) as task:
            await client_ready(client)
            server.go.set()
            await reached(
                lambda: task.done() or any(map(logged_in, server.connections[1:])), 'done with the first session', 10
            )
            await reached(lambda: ended_early, 'at the end of the stream', 0)
            logins = ['IDENTIFY' if c.ops(IDENTIFY) else 'RESUME' for c in server.connections[1:]]
            return logins, await outcome(task, 0.1)


async def expired_session_code_overwritten():
    logins, ended = await discord_closed_for_good(4009)
    return verdict(logins == ['RESUME'], logins == ['IDENTIFY'], f'4009: then {logins}, connect(): {ended[:90]}')


async def close_code_overwritten():
    logins, ended = await discord_closed_for_good(4004)
    refused = ended.startswith('ConnectionClosed') and '4004' in ended
    return verdict(logins == ['RESUME'], not logins and refused, f'4004: then {logins}, connect(): {ended[:90]}')


CASES = {name: fn for name, fn in list(globals().items()) if asyncio.iscoroutinefunction(fn) and fn.__module__ == __name__}
for helper in (
    'normal',
    'next_login',
    'logins_after_drop',
    'client_ready',
    'close_times_out',
    'refused_resumes',
    'lose_connection',
    'reopened_under_a_held_hook',
    'reopened_while_closing',
    'dispatched_from_thread',
    'restarts',
    'sharded_restart',
    'sharded_reopened',
    'discord_closed_for_good',
):
    del CASES[helper]
