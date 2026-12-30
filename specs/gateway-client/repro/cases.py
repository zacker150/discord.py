"""One case per bug. Each returns ``(reproduced, evidence)``.

``python run.py`` runs all of them, each in its own process.
"""

import asyncio
import contextlib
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
    FakeDiscord, NoWaitClient, make_client, outcome, until,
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
            ended = await outcome(task, 2)
            return 'AttributeError' in ended, f'connect(): {ended}; connections: {len(server.connections)}'


async def close_while_waiting_for_hello():
    async def on_connection(server, conn):
        await conn.read_forever()

    async with FakeDiscord(on_connection) as server:
        client = make_client()
        async with running(client) as task:
            await until(lambda: server.connections)
            await asyncio.sleep(0.1)
            await client.close()
            ended = await outcome(task, 2)
            return 'AttributeError' in ended, f'connect() after close(): {ended}'


async def resume_without_session():
    # The connection drops between IDENTIFY and READY. RESUME needs a session ID, so a null one is an
    # invalid payload, which is close code 4002.
    async def on_connection(server, conn):
        await conn.hello()
        await next_login(conn)
        await conn.ws.close(code=4000 if conn.number == 1 else 4002)

    backoff(0.01)
    async with FakeDiscord(on_connection) as server:
        client = make_client()
        async with running(client):
            await until(lambda: len(server.connections) >= 20)
            resumes = [r for c in server.connections for r in c.ops(RESUME)]
            null = [r for r in resumes if r['session_id'] is None]
            identifies = sum(len(c.ops(IDENTIFY)) for c in server.connections)
            return len(null) > 1, f'{len(null)} RESUMEs with session_id=None, {identifies} IDENTIFY'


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
            await until(lambda: len(server.connections) >= 3 and server.connections[2].ops(IDENTIFY))
            path = server.connections[2].path
            return (
                path == '/resume',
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
            await until(lambda: len(client.dials) >= 21 or len(server.connections) > 1)
            paths = [u.path for u in client.dials[1:]]
            return (
                len(paths) >= 20 and set(paths) == {'/resume'},
                f'{len(paths)} attempts after the drop, all to {set(paths)}, {len(delays)} backoffs',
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
            await until(lambda: len(server.connections) >= 2)
            ended = await outcome(task, 1)
            first, second = server.connections[:2]
            return second.query != first.query, f'query first {first.query}, fallback {second.query}; connect(): {ended}'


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
            await until(lambda: len(server.connections) >= 20)
            logins = [IDENTIFY if c.ops(IDENTIFY) else RESUME for c in server.connections[1:]]
            return logins.count(RESUME) >= 18 and logins.count(
                IDENTIFY
            ) == 0, f'after the drop: {logins.count(RESUME)} RESUMEs, {logins.count(IDENTIFY)} IDENTIFYs'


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
            await until(lambda: server.connections)
            await asyncio.sleep(2)
            count = len(server.connections)
            # With a pause of 1 s after each failure there would be at most 3
            return count > 5 and not delays, f'{count} connections in 2 s, {len(delays)} backoffs'


async def close_during_backoff():
    async def on_connection(server, conn):
        await normal(server, conn)

    delays = backoff(1000.0)  # the real delay reaches 1024 s
    async with FakeDiscord(on_connection):
        client = make_client()
        await client.login('token')
        DiscordWebSocket.DEFAULT_GATEWAY = DiscordWebSocket.DEFAULT_GATEWAY.with_path('/nothing')
        task = asyncio.create_task(client.connect())
        await until(lambda: delays)
        await client.close()
        ended = await outcome(task, 1.5)
        task.cancel()
        return ended == 'running', f'connect() 1.5 s after close() finished: {ended}'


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
            await until(lambda: conn.ws.close_code is not None)
            return (
                conn.ws.close_code != 1000,
                f'close() asked for 1000, Discord received {conn.ws.close_code}; connect(): {ended}',
            )


async def client_ready(client):
    assert await until(lambda: client.is_ready()), 'never ready'


class SlowVoice:
    async def disconnect(self, *, force):
        await asyncio.sleep(0.5)


async def cancelled_close():
    async def on_connection(server, conn):
        await normal(server, conn)

    async with FakeDiscord(on_connection):
        client = make_client()
        async with running(client) as task:
            await client_ready(client)
            client._connection._voice_clients[1] = SlowVoice()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(client.close(), 0.1)
            ended = await outcome(task, 1.5)
            second = await outcome(asyncio.ensure_future(client.close()), 1)
            return (
                ended == 'running' and client.ws.open,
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
            return ended == 'cancelled', f'another close() caller, never cancelled itself, ended: {ended}'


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
            return (
                ended == 'running' and client.ws.open,
                f'close(): {first}; again: {second}; is_closed()={client.is_closed()}, socket open={client.ws.open}, connect(): {ended}',
            )


async def dispatch_after_close():
    class Listening(discord.Client):  # keeps the default 5 s pause before IDENTIFY
        async def on_disconnect(self):
            pass

    async def on_connection(server, conn):
        await conn.hello()
        await next_login(conn)
        await conn.ready(server)
        await asyncio.sleep(0.2)
        await conn.send(INVALID, False)
        await conn.read_forever()

    async with FakeDiscord(on_connection) as server:
        client = make_client(Listening)
        async with running(client) as task:
            await until(lambda: len(server.connections) == 2)
            await asyncio.sleep(0.2)
            await client.close()
            ended = await outcome(task, 8)
            return 'AttributeError' in ended, f'connect() after close(): {ended}'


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
            return 'AttributeError' in ended, f'connect() after close(): {ended}'


class SlowHook(discord.Client):
    async def before_identify_hook(self, shard_id, *, initial=False):
        await asyncio.sleep(3600)


async def orphan_connection():
    # connect() gives up on an attempt after 60 s. Shortened to 0.5 s here.
    wait_for = asyncio.wait_for
    asyncio.wait_for = lambda coro, timeout: wait_for(coro, 0.5 if timeout == 60.0 else timeout)
    backoff(1000.0)

    async def on_connection(server, conn):
        await conn.hello(0.2)
        await conn.read_forever()

    async with FakeDiscord(on_connection) as server:
        client = make_client(SlowHook)
        async with running(client):
            await until(lambda: server.connections)
            conn = server.connections[0]
            await asyncio.sleep(1)
            before = len(conn.ops(HEARTBEAT))
            await asyncio.sleep(1)
            after = len(conn.ops(HEARTBEAT))
            return (
                after > before and client.ws is None,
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
        await until(heartbeat_threads)
        task.cancel()
        await asyncio.wait([task])
        await client.close()
        await asyncio.sleep(1)
        threads = heartbeat_threads()
        return bool(threads), f'connect() and close() are done, heartbeat threads alive 1 s later: {len(threads)}'


async def orphan_after_failed_reply():
    # Discord asks for a heartbeat and the connection is lost before the answer: the send raises out of poll_event
    async def on_connection(server, conn):
        await normal(server, conn)

    backoff(0.01)
    async with FakeDiscord(on_connection):
        client = make_client()
        async with running(client):
            await client_ready(client)
            old = client.ws
            old.socket._response.connection.transport.close()
            old.socket._reader.feed_data(aiohttp.WSMessage(aiohttp.WSMsgType.TEXT, '{"op": 1, "d": null}', None), 0)
            await until(lambda: client.ws is not old)
            await asyncio.sleep(1)
            thread = old._keep_alive
            alive = thread is not None and thread.is_alive()
            return (
                alive,
                f'client moved on to a new websocket: {client.ws is not old}; old heartbeat thread alive 1 s later: {alive}',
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
            while not client.ws.is_ratelimited():
                await client.change_presence()
                sent += 1
            server.go.set()
            await asyncio.sleep(1.5)
            replies = len(server.connections[0].ops(HEARTBEAT)) - server.before
            return (
                replies == 0 and client.ws.sequence == 1,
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
    handler.stop()
    ws.loop.close()
    await asyncio.sleep(10.5)  # it waits 10 s at a time
    return handler.is_alive(), f'10 s after stop() and loop.close(): thread alive={handler.is_alive()}'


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
            ended = await outcome(task, 1.5)
            return 'Session is closed' in ended, f'start() after close() and clear(): {ended}'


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
            await until(lambda: len(server.connections) == 2)
            await asyncio.sleep(1.5)
            beats = len(server.connections[1].ops(HEARTBEAT))
            return beats <= 1 and bool(
                errors
            ), f'heartbeats in 1.5 s at a 0.2 s interval: {beats}; thread died with {errors}'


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
                await until(lambda: len(server.connections) == 2)
                ready = await until(client.is_ready, 2)
                resumes = server.connections[1].ops(RESUME)
                return bool(
                    resumes
                ) and not ready, f'reopened client sent {len(resumes)} RESUME; is_ready() after 2 s: {ready}'


async def old_loop_survives_clear():
    fix_connector()

    class Slow(discord.Client):
        hold = True

        async def before_identify_hook(self, shard_id, *, initial=False):
            if self.hold:
                await asyncio.sleep(0.5)

    async def on_connection(server, conn):
        await normal(server, conn)

    backoff(0.01)
    async with FakeDiscord(on_connection) as server:
        client = make_client(Slow)
        async with client:
            old = asyncio.create_task(client.start('token'))
            await until(lambda: server.connections)
            await asyncio.sleep(0.1)
            await client.close()
        client.clear()
        client.hold = False
        async with client:
            async with running(client) as new:
                await asyncio.sleep(2)
                live = [c for c in server.connections if (c.ops(IDENTIFY) or c.ops(RESUME)) and not c.ws.closed]
                state = await outcome(old, 0.1), await outcome(new, 0.1)
                old.cancel()
                return len(
                    live
                ) > 1, f'{len(live)} live logged-in connections for one client; old and new connect(): {state}'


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
            await until(lambda: len(server.connections) >= 20 or any(c.ops(IDENTIFY) for c in server.connections[1:]), 15)
            logins = [IDENTIFY if c.ops(IDENTIFY) else RESUME for c in server.connections[1:]]
            resumes, identifies = logins.count(RESUME), logins.count(IDENTIFY)
            return resumes >= 5 and not identifies, f'{code}: {resumes} RESUMEs, {identifies} IDENTIFYs after the drop'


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
            await client.close()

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
            return (
                closed != 'returned' or client.ws.open,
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
        reproduced = 'PrivilegedIntents' in ended and not session.closed
        await client.close()
        return reproduced, result


async def lose_connection(how, client):
    """With reconnect=False: log in, then lose the connection, or be asked to reconnect."""

    async def on_connection(server, conn):
        await conn.hello()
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
        await conn.read_forever()

    async with FakeDiscord(on_connection) as server:
        task = asyncio.create_task(client.start('token', reconnect=False))
        await until(lambda: task.done() or len(server.connections) > 1, 3)
        ended = await outcome(task, 0.2)
        count, closed = len(server.connections), client.is_closed()
        await client.close()
        await asyncio.wait([task])
        return count, f'{how}: {count} connections, connect(): {ended}, is_closed()={closed}'


async def reconnect_false_after_loss():
    results = [
        await lose_connection('close code', make_client()),
        await lose_connection('network', make_client()),
        await lose_connection('silence', make_client(heartbeat_timeout=0.5)),
    ]
    return any(count > 1 for count, _ in results), '; '.join(text for _, text in results)


async def reconnect_false_after_loss_sharded():
    count, text = await lose_connection('close code', make_client(Sharded, shard_count=1))
    return count > 1, text


async def reconnect_false_follows_discord():
    results = [await lose_connection(how, make_client()) for how in ('RECONNECT', 'INVALID_SESSION')]
    return any(count == 1 for count, _ in results), '; '.join(text for _, text in results)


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
        return client.calls > 1, f'the bot closed itself once, its close() ran {client.calls} times'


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
            await held.wait()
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
                return (
                    len(live) != 1 or new_ended != 'running',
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
            await until(lambda: len(server.connections) >= 3 and server.connections[2].ops(RESUME))
            third = server.connections[2]
            session = third.ops(RESUME)[0]['session_id'] if third.ops(RESUME) else None
            return session != 'session-1', f'after a fallback IDENTIFY without READY, the client resumes {session}'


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
        async with running(make_client()):
            await until(lambda: len(server.connections) >= 4 and server.connections[3].ops(RESUME))
            fourth = server.connections[3]
            return bool(fourth.ops(RESUME)) and fourth.path != '/resume', (
                f'the resume URL answers 503 once, and the fallback is dropped; ws paths: {[c.path for c in server.connections]}'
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
            await asyncio.wait([task])
        client.clear()
        async with client:
            async with running(client):
                await client_ready(client)
                ended = await outcome(waiter, 0.2)
                waiter.cancel()
                return ended == 'running', f'the reopened client is ready, the old wait_until_ready() is {ended}'


def live_connections(server):
    return [c for c in server.connections if (c.ops(IDENTIFY) or c.ops(RESUME)) and not c.ws.closed]


async def reopened_while_closing(*, timed_out):
    """clear() and start() while the closing still runs, because disconnecting voice takes 0.5 s."""
    backoff(0.05)
    async with FakeDiscord(normal) as server:
        client = make_client()
        old = asyncio.create_task(client.start('token'))
        await client_ready(client)
        client._connection._voice_clients[1] = SlowVoice()
        if timed_out:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(client.close(), 0.1)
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
            await asyncio.wait([closing])
        return live != 1 or broken or not client.is_ready(), result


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
            return where != [
                (True, True)
            ], f"handler ran in the client's (thread, loop): {where}, dispatch() raised {errors}"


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
        return (
            not used or not reopened.startswith('RuntimeError') or not ready or not kept,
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
            return (
                not has_socket or not resumed or ended != 'running',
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
                await asyncio.wait([closing])
            seen.append((ended, client.is_closed()))
            client.clear()  # at once, with no other await after start()
            await asyncio.wait([closing])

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
        try:
            result = await asyncio.wait_for(restarts(make_client(Listening)), 20)
        except Exception as exc:
            result = f'{type(exc).__name__}: {exc}'
        return (
            ready != [False] * 3 or result != [('returned', True)] * 3,
            f'on_ready ran {len(ready)} times in 3 rounds; rounds: {result}',
        )


async def sharded_restart(**options):
    async with FakeDiscord(normal) as server:
        client = make_client(Sharded, shard_count=1)
        try:
            result = await asyncio.wait_for(restarts(client, **options), 20)
        except Exception as exc:
            result = f'{type(exc).__name__}: {exc}'
        expected = [('cancelled' if options.get('cancel') else 'returned', True)] * 3
        return (
            result != expected or len(server.connections) != 3,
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
    return ended != 'returned', f'close() after close() and clear(): {ended}'


async def sharded_dispatch_after_clear():
    handled = []

    async def dispatch(client):
        async def on_song_end():
            handled.append(1)

        client.on_song_end = on_song_end
        client.dispatch('song_end')
        await asyncio.sleep(0.1)

    ended = await sharded_reopened(dispatch)
    return ended != 'returned' or not handled, f'dispatch() between clear() and start(): {ended}, handled={bool(handled)}'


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
    return bool(bad), f'{len(results)} places, of which start() did not return: {bad}'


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
        await until(lambda: delays)
        client._connection._voice_clients[1] = Slow()
        closing = asyncio.create_task(client.close())
        await asyncio.sleep(0.2)
        before = await outcome(task, 0.1)
        task.cancel()
        after = await outcome(task, 0.5)
        return after == 'running' or closing.done(), f'start() while closing: {before}; after cancelling it: {after}'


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
        await entered.wait()
        task.cancel()
        ended = await outcome(task, 2)
        server.go.set()
        await asyncio.sleep(0.3)
        return ended == 'running', f'2 s after cancelling: {ended}; close code that the server got: {server.got}'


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
    receive = DiscordClientWebSocketResponse.receive

    async def ending(self, *args, **kwargs):
        msg = await receive(self, *args, **kwargs)
        if msg.type is aiohttp.WSMsgType.CLOSE and msg.data == code:
            self._response.connection.transport.close()
        return msg

    DiscordClientWebSocketResponse.receive = ending
    backoff(0.01)
    async with FakeDiscord(on_connection) as server:
        server.go = asyncio.Event()
        client = make_client()
        async with running(client) as task:
            await client_ready(client)
            server.go.set()
            await until(lambda: task.done() or len(server.connections) > 1, 3)
            await asyncio.sleep(0.2)
            logins = ['IDENTIFY' if c.ops(IDENTIFY) else 'RESUME' for c in server.connections[1:]]
            return logins, f'{code}: then {logins}, connect(): {(await outcome(task, 0.1))[:90]}'


async def expired_session_code_overwritten():
    logins, result = await discord_closed_for_good(4009)
    return logins != ['IDENTIFY'], result


async def close_code_overwritten():
    logins, result = await discord_closed_for_good(4004)
    return bool(logins), result


CASES = {name: fn for name, fn in list(globals().items()) if asyncio.iscoroutinefunction(fn) and fn.__module__ == __name__}
for helper in (
    'normal',
    'next_login',
    'client_ready',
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
