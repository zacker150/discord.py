"""Does anything suspend between reading the reply to a callback request and returning it to the caller?

A cancel in such a suspension loses an answer that was already read. This uses the real aiohttp client, and a real aiohttp
server on 127.0.0.1. DISCORD_PY names the checkout to test, as in repro.py.
"""

import asyncio
import io

import aiohttp
from aiohttp import web
from fake_discord import AsyncWebhookAdapter, discord

from discord.http import Route
from discord.webhook import async_

server = {}
parsed, late = False, 0


async def callback(request):
    if server['reads_upload']:
        await request.read()
    accepted = server['status'] == 200
    body = '{"interaction": {"id": "1", "type": 2}}' if accepted else '{"code": 40060, "message": "acknowledged"}'
    limits = {'X-Ratelimit-Remaining': '0', 'X-Ratelimit-Reset-After': '0.3'} if server['limited'] else {}
    return web.Response(status=server['status'], body=body, headers={'Content-Type': 'application/json', **limits})


class Steps:
    """Awaits a coroutine and counts how often it suspends once the reply was parsed."""

    def __init__(self, coro):
        self.coro = coro

    def __await__(self):
        global late
        steps, error = self.coro.__await__(), None
        while True:
            try:
                waits_for = steps.throw(error) if error else next(steps)
            except StopIteration as e:
                return e.value
            late += parsed
            error = None
            try:
                yield waits_for
            except BaseException as e:
                error = e


async def json_or_text(response, original=async_.json_or_text):
    global parsed
    data = await original(response)
    parsed = True
    return data


async def measure(session, upload):
    global parsed, late
    parsed, late = False, 0
    fields, files = [{'name': 'payload_json', 'value': '{}'}], []
    if upload:
        files = [discord.File(io.BytesIO(b'x' * upload), 'f')]
        fields.append({'name': 'files[0]', 'value': files[0].fp, 'filename': 'f'})
    route = Route('POST', '/callback', webhook_id=1, webhook_token='token')
    try:
        await Steps(AsyncWebhookAdapter().request(route, session=session, multipart=fields, files=files))
    except discord.HTTPException as e:
        return e.code, late
    return 'ok', late


async def main():
    print('testing', discord.__file__, 'with aiohttp', aiohttp.__version__)
    async_.json_or_text = json_or_text
    app = web.Application(client_max_size=1 << 30)
    app.router.add_post('/callback', callback)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, '127.0.0.1', 0).start()
    Route.BASE = 'http://127.0.0.1:%s' % runner.addresses[0][1]
    async with aiohttp.ClientSession() as session:
        for limited in (False, True):
            for status in (200, 400):
                for upload in (0, 1000, 30_000_000):
                    for reads_upload in (True, False):
                        server.update(status=status, reads_upload=reads_upload, limited=limited)
                        result, count = await measure(session, upload)
                        print(f'{limited=!s:14} {upload=:<9} {reads_upload=!s:5}  {result:5}  suspensions: {count}')
    await asyncio.sleep(0.5)  # a limiter that releases its locks later
    await runner.cleanup()


if __name__ == '__main__':
    asyncio.run(main())
