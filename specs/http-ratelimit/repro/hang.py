"""A route's limiter becomes one with a second one, and that one with a third. Does everybody follow?

SEND and PINS share the bucket H. TYPING has the bucket H2. PINS moves to H2 while its reply is on its way.

python hang.py [LIMIT]    2 requests per 5 s if LIMIT is left out
Run it from the root of the repository, with PYTHONPATH=. to pick the library.
"""

from __future__ import annotations

import asyncio
import sys
from typing import Any, Dict

import discord
from discord.http import Route

from harness import FakeDiscord, client, run

SEND = ('POST', '/channels/{channel_id}/messages')
PINS = ('GET', '/channels/{channel_id}/pins')
TYPING = ('POST', '/channels/{channel_id}/typing')


def hang(limit: int, *, steps: bool = False) -> Dict[str, Any]:
    """When does each call end? A call that still waits after an hour has no entry."""
    ends: Dict[str, Any] = {}

    async def main():
        loop = asyncio.get_running_loop()
        moved = slow = False
        server = FakeDiscord(limit, 5, steps=steps)
        server.bucket_of = lambda url: ('H2', 'b2') if 'typing' in url or (moved and 'pins' in url) else ('H', 'b1')  # type: ignore

        async def handler(url):
            nonlocal slow
            reply = server.handle(url)
            delay, slow = (2.0 if slow else 0.1), False
            await asyncio.sleep(delay)
            return reply

        http = client(handler)

        async def call(name, kind):
            await http.request(Route(*kind, channel_id=1))
            ends[name] = round(loop.time(), 1)

        await call('PINS 1', PINS)
        await call('TYPING 1', TYPING)
        moved = slow = True
        tasks = [asyncio.create_task(call('PINS 2', PINS))]  # its reply names H2
        await asyncio.sleep(0.1)
        # The reply to SEND 1 names H, so the limiter of SEND and that of PINS become one. SEND 2 and SEND 3 wait there.
        tasks += [asyncio.create_task(call(f'SEND {i}', SEND)) for i in (1, 2, 3)]
        await asyncio.wait(tasks, timeout=3600)
        tasks += [asyncio.create_task(call(*args)) for args in (('SEND 4', SEND), ('PINS 3', PINS), ('TYPING 2', TYPING))]
        await asyncio.wait(tasks, timeout=3600)
        for task in tasks:
            task.cancel()
        await asyncio.sleep(1000)
        ends['tokens counted for good'] = sum(bucket.outgoing for bucket in set(http._buckets.values()))

    run(main)
    return ends


if __name__ == '__main__':
    print(discord.__file__, hang(int(sys.argv[1]) if len(sys.argv) > 1 else 2, steps='steps' in sys.argv), sep='\n')
