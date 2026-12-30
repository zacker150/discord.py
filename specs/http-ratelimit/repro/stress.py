"""Random traffic on a fake clock, with the real library code. Prints what went wrong, summed over many runs.

python stress.py            with timeouts, which cancel requests
python stress.py no-cancel  without
Run it from the root of the repository, with PYTHONPATH=. to pick the library.
"""

from __future__ import annotations

import asyncio
import collections
import math
import random
import sys

import discord
from harness import FakeDiscord, client, run, send


def one(seed: int, cancel: bool) -> collections.Counter:
    rnd = random.Random(seed)
    stats: collections.Counter = collections.Counter()

    async def main():
        loop = asyncio.get_running_loop()
        server = FakeDiscord(rnd.choice([1, 2, 5]), 5)
        style = rnd.choice(['milliseconds', 'whole seconds', 'missing'])  # of X-RateLimit-Reset

        sent = {}

        async def handler(url):
            await asyncio.sleep(rnd.choice([0, 0.05, 0.1]))
            if rnd.random() < 0.05:
                raise OSError('lost before Discord saw it')
            if rnd.random() < 0.02:
                server.global_until = max(server.global_until, loop.time() + rnd.choice([1, 3]))
            sent[asyncio.current_task()] = loop.time()
            reply = server.handle(url)
            if style == 'missing':
                reply.headers.pop('X-Ratelimit-Reset', None)
            elif style == 'whole seconds' and 'X-Ratelimit-Reset' in reply.headers:
                reply.headers['X-Ratelimit-Reset'] = str(math.ceil(float(reply.headers['X-Ratelimit-Reset'])))
            await asyncio.sleep(rnd.choice([0, 0.05, 0.3]))
            return reply

        http = client(handler)
        waited = 0.0

        async def call():
            nonlocal waited
            await asyncio.sleep(rnd.random() * 60)
            start = loop.time()
            timeout = rnd.choice([None, None, 1, 4, 8]) if cancel else None
            try:
                await asyncio.wait_for(http.request(send(rnd.choice([1, 1, 2]))), timeout)
                stats['ok'] += 1
                waited += sent[asyncio.current_task()] - start
            except asyncio.TimeoutError:
                stats['timeout'] += 1
                stats['late cancellation'] += loop.time() - start > (timeout or 0) + 0.01
            except OSError:
                stats['lost'] += 1

        await asyncio.wait_for(asyncio.gather(*(call() for _ in range(rnd.choice([10, 40])))), 100000)
        stats['429 for a bucket'] += server.count('429')
        stats['seconds until sent'] += round(waited)
        stats['429 for the global limit'] += server.count('global 429')
        await asyncio.sleep(1000)
        stats['bucket not removable'] += sum(not b.is_inactive() for b in http._buckets.values())

    try:
        run(main)
    except Exception as e:
        stats[f'stuck or failed run: {type(e).__name__}'] += 1
    return stats


if __name__ == '__main__':
    total: collections.Counter = collections.Counter()
    for seed in range(1500):
        total += one(seed, 'no-cancel' not in sys.argv)
    print(discord.__file__, dict(total), sep='\n')
