"""python limits.py: the known limits from the README. They happen with and without the proposed fixes."""

import asyncio
import os

import aiohttp
from discord import app_commands

from cases import NoWaitClient, client_ready, fix_connector, live_connections, next_login, normal, running
from fake_discord import FakeDiscord, make_client, outcome, until


async def nested():
    class T(app_commands.Translator):
        async def translate(self, *a):
            return None

        async def unload(self):
            await asyncio.create_task(client.close())

    async with FakeDiscord(normal):
        client = make_client()
        tree = app_commands.CommandTree(client)
        _task = asyncio.create_task(client.start('token'))
        await client_ready(client)
        await tree.set_translator(T())
        print(
            'close() whose cleanup waits for a task that awaits close():',
            await outcome(asyncio.ensure_future(client.close()), 2),
            flush=True,
        )


async def override():
    class C(NoWaitClient):
        calls = 0

        async def close(self):
            self.calls += 1
            await asyncio.sleep(0.5)
            await super().close()

    async def peer(server, conn):
        await conn.hello()
        await next_login(conn)
        await conn.ready(server)
        await asyncio.sleep(0.4)
        await conn.ws.close(code=4000)

    async with FakeDiscord(peer):
        client = make_client(C)
        task = asyncio.create_task(client.start('token', reconnect=False))
        await client_ready(client)
        mine = asyncio.create_task(client.close())
        await outcome(task, 3)
        await mine
        print('overridden close() calls, one of them ours:', client.calls, flush=True)


async def privileged():
    async def peer(server, conn):
        await conn.hello()
        await next_login(conn)
        await conn.ws.close(code=4014)

    async with FakeDiscord(peer):
        client = make_client()
        print(
            '4014, reconnect=False:',
            (await outcome(asyncio.create_task(client.start('token', reconnect=False))))[:40],
            client.is_closed(),
            flush=True,
        )


async def closed_as_the_handshake_ends():
    # The trace callback runs after the response to the handshake, and before aiohttp uses the connection
    async def on_request_end(session, context, params):
        if params.url.path == '/gw':
            await client.close()

    trace = aiohttp.TraceConfig()
    trace.on_request_end.append(on_request_end)
    async with FakeDiscord(normal):
        client = make_client(http_trace=trace)
        ended = await outcome(asyncio.create_task(client.start('token')), 5)
        print(f'close() as the handshake ends: start() ended with {ended!r}', flush=True)


async def clear_without_close():
    async with FakeDiscord(normal) as server:
        client = make_client()
        old = asyncio.create_task(client.start('token'))
        await client_ready(client)
        client.clear()
        new = asyncio.create_task(client.start('token'))
        await until(lambda: len(server.connections) == 2)
        await client_ready(client)
        print(
            f'clear() and start() without close(): {len(live_connections(server))} live connections, '
            f'old start(): {await outcome(old, 0.1)}, new start(): {await outcome(new, 0.1)}',
            flush=True,
        )


async def old_ready_task():
    fix_connector()

    async def peer(server, conn):
        if conn.number == 1:
            return await normal(server, conn)
        await conn.hello()
        await next_login(conn)
        await conn.read_forever()  # the second READY never comes

    async with FakeDiscord(peer) as server:
        client = make_client(guild_ready_timeout=1.0)
        async with client:
            old = asyncio.create_task(client.start('token'))
            await until(lambda: client.ws and client.ws.session_id)
            await client.close()
            await asyncio.wait([old])
        client.clear()
        async with client:
            async with running(client):
                await until(lambda: len(server.connections) == 2)
                early = await until(client.is_ready, 2)
                print('reopened client without READY: is_ready() becomes', early)


async def main():
    await override()
    await privileged()
    await old_ready_task()
    await clear_without_close()
    await closed_as_the_handshake_ends()
    await nested()
    os._exit(0)


asyncio.run(main())
