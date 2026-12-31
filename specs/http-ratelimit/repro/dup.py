"""Several limiters count one Discord bucket and never learn it. How many calls fail, after five 429s?

nohash            3 routes of one client share the bucket, and no reply names a hash
two, three, four  that many clients with one token (several processes of one bot) use one route

python dup.py KIND RUNS LOWEST HIGHEST [CALLS [LIMIT]] [steps]
LOWEST and HIGHEST: how many seconds a request needs to reach Discord, and its reply to come back.
CALLS: per limiter, all at once. 12 if left out. LIMIT: the bucket allows that many per 5 s. 5 if left out.
steps: one request is free after each step, see harness.py. If left out, all are free when the window ends.
Run it from the root of the repository, with PYTHONPATH=. to pick the library.
"""

from __future__ import annotations

import asyncio
import collections
import random
import sys

import discord
from discord.http import Route

from hang import PINS, SEND, TYPING
from harness import FakeDiscord, client, run

CLIENTS = {'nohash': 1, 'two': 2, 'three': 3, 'four': 4}


def dup(
    seed: int, kind: str, lowest: float, highest: float, calls: int = 12, limit: int = 5, *, steps: bool = False
) -> collections.Counter:
    rnd = random.Random(seed)
    stats: collections.Counter = collections.Counter()

    async def main():
        server = FakeDiscord(limit, 5, steps=steps)
        server.bucket_of = lambda url: ('H', 'channel 1')  # type: ignore

        async def handler(url):
            await asyncio.sleep(rnd.uniform(lowest, highest))
            reply = server.handle(url)
            if kind == 'nohash':
                del reply.headers['X-Ratelimit-Bucket']
            await asyncio.sleep(rnd.uniform(lowest, highest))
            return reply

        async def call(http, route):
            try:
                await http.request(Route(*route, channel_id=1))
                stats['ok'] += 1
            except discord.HTTPException:
                stats['failed'] += 1

        clients = [client(handler) for _ in range(CLIENTS[kind])]
        routes = (SEND, PINS, TYPING) if kind == 'nohash' else (SEND,)
        await asyncio.gather(*(call(http, route) for http in clients for route in routes for _ in range(calls)))
        stats['429'] += server.count('429')
        stats['seconds'] += round(asyncio.get_running_loop().time())

    run(main)
    return stats


if __name__ == '__main__':
    numbers = [arg for arg in sys.argv[2:] if arg != 'steps']
    args = (sys.argv[1], float(numbers[1]), float(numbers[2]), *map(int, numbers[3:]))
    total = sum((dup(seed, *args, steps='steps' in sys.argv) for seed in range(int(numbers[0]))), collections.Counter())
    print(discord.__file__, {name: total[name] for name in ('ok', 'failed', '429', 'seconds')}, sep='\n')
