"""python limits.py: the known limits from the README. They happen with and without the fixes.

Exits with 1 if one of them ends in another way than described there.
"""

import asyncio
import os
import sys

import aiohttp
from discord import app_commands

from cases import NoWaitClient, client_ready, live_connections, next_login, normal
from fake_discord import FakeDiscord, make_client, outcome, reached


as_described = []


def show(expected, text):
    as_described.append(bool(expected))
    print(text if expected else f'NOT AS DESCRIBED: {text}', flush=True)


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
        ended = await outcome(asyncio.ensure_future(client.close()), 2)
        show(ended == 'running', f'close() whose cleanup waits for a task that awaits close(): {ended}')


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
        show(client.calls == 2, f'overridden close() calls, one of them ours: {client.calls}')


async def privileged():
    async def peer(server, conn):
        await conn.hello()
        await next_login(conn)
        await conn.ws.close(code=4014)

    async with FakeDiscord(peer):
        client = make_client()
        ended = await outcome(asyncio.create_task(client.start('token', reconnect=False)))
        closed = client.is_closed()
        show(ended.startswith('ConnectionClosed') and closed, f'4014, reconnect=False: {ended[:40]} {closed}')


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
        show(ended.startswith('AssertionError'), f'close() as the handshake ends: start() ended with {ended!r}')


async def clear_without_close():
    async with FakeDiscord(normal) as server:
        client = make_client()
        old = asyncio.create_task(client.start('token'))
        await client_ready(client)
        client.clear()
        new = asyncio.create_task(client.start('token'))
        await reached(lambda: len(live_connections(server)) == 2, 'connected twice')
        await client_ready(client)
        live, states = len(live_connections(server)), (await outcome(old, 0.1), await outcome(new, 0.1))
        show(
            live == 2 and states == ('running', 'running'),
            f'clear() and start() without close(): {live} live connections, old start(): {states[0]}, new start(): {states[1]}',
        )


async def main():
    await override()
    await privileged()
    await clear_without_close()
    await closed_as_the_handshake_ends()
    await nested()
    sys.stdout.flush()
    os._exit(not all(as_described))


asyncio.run(asyncio.wait_for(main(), 90))
