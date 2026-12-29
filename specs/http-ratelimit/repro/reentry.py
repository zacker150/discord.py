"""A trace callback awaits a request to the bucket of the request it is called from. Real aiohttp, local server.

Run it like stress.py. It takes about 8 seconds.
"""

from __future__ import annotations

import asyncio

import aiohttp
from aiohttp import web

import discord
from discord.http import HTTPClient, Route

from harness import bucket_headers


async def main(callback: str, first_use: bool) -> None:
    async def handler(request):
        return web.json_response({}, headers=bucket_headers(5, 4, 1))

    app = web.Application()
    app.router.add_route('*', '/{path:.*}', handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '127.0.0.1', 0)
    await site.start()
    Route.BASE = f'http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}'  # type: ignore

    trace = aiohttp.TraceConfig()
    armed = False
    http = HTTPClient(asyncio.get_running_loop(), http_trace=trace)

    async def send() -> str:
        try:
            await asyncio.wait_for(http.request(Route('POST', '/channels/{channel_id}', channel_id=1)), 3)
        except asyncio.TimeoutError:
            return 'hangs until cancelled'
        return 'ok'

    async def inside(session, context, params):
        nonlocal armed
        if armed:
            armed = False
            await http.request(Route('POST', '/channels/{channel_id}', channel_id=1))

    getattr(trace, callback).append(inside)
    await http.static_login('x')
    if not first_use:
        await send()
    armed = True
    print(callback, 'first use' if first_use else 'limit known', '| outer:', await send(), '| next:', await send())
    await http.close()
    await runner.cleanup()


if __name__ == '__main__':
    print(discord.__file__)
    for callback in ('on_request_start', 'on_request_end'):
        for first_use in (True, False):
            asyncio.run(main(callback, first_use))
