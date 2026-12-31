"""Random traffic on a fake clock, with the real library code. Prints what went wrong, summed over many runs.

python stress.py            with timeouts, which cancel requests
python stress.py no-cancel  without
python stress.py waiting    how long do requests wait, for different delays of the network?
With `steps` as another argument, one request is free after each step, see harness.py.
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


def one(seed: int, cancel: bool, *, steps: bool = False) -> collections.Counter:
    rnd = random.Random(seed)
    stats: collections.Counter = collections.Counter()

    async def main():
        loop = asyncio.get_running_loop()
        server = FakeDiscord(rnd.choice([1, 2, 5]), 5, steps=steps)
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


# How long a request needs to reach Discord, and how long its reply needs to come back
NETWORKS = {
    'fast': lambda rnd: (rnd.uniform(0.02, 0.06), rnd.uniform(0.02, 0.06)),
    'replies overtake each other': lambda rnd: (rnd.choice([0.02, 0.05, 0.3]), rnd.choice([0.02, 0.1, 0.6, 2.5])),
    'one of 5 replies takes 4 or 12 s': lambda rnd: (rnd.uniform(0.01, 0.05), rnd.choice([0.02] * 8 + [4, 12])),
    'one of 4 requests takes 3 s': lambda rnd: (rnd.choice([0.02, 0.05, 0.05, 3]), 0.02),
}


def waiting(seed: int, network, *, steps: bool = False) -> collections.Counter:
    """60 requests in 60 s on a bucket of 5 per 5 s. Each version of the library gets the same requests and delays."""
    rnd = random.Random(seed)
    plan = [(rnd.random() * 60, [network(rnd) for _ in range(5)]) for _ in range(60)]
    stats: collections.Counter = collections.Counter()

    async def main():
        loop = asyncio.get_running_loop()
        server = FakeDiscord(5, 5, steps=steps)
        delays, accepted = {}, {}

        async def handler(url):
            there, back = delays[asyncio.current_task()].pop()
            await asyncio.sleep(there)
            reply = server.handle(url)
            accepted[asyncio.current_task()] = loop.time()
            await asyncio.sleep(back)
            return reply

        http = client(handler)

        async def call(start, mine):
            delays[asyncio.current_task()] = list(mine)
            await asyncio.sleep(start)
            try:
                await http.request(send())
            except discord.HTTPException:
                stats['failed'] += 1
            else:
                stats['seconds until accepted'] += accepted[asyncio.current_task()] - start
                stats['seconds until the call returns'] += loop.time() - start

        await asyncio.gather(*(call(*entry) for entry in plan))
        stats['429s'] += server.count('429')

    run(main)
    return stats


if __name__ == '__main__':
    if 'waiting' in sys.argv:
        for name, network in NETWORKS.items():
            sums = sum((waiting(seed, network, steps='steps' in sys.argv) for seed in range(200)), collections.Counter())
            print(name, {key: round(value) for key, value in sums.items()})
        sys.exit()
    total: collections.Counter = collections.Counter()
    for seed in range(1500):
        total += one(seed, 'no-cancel' not in sys.argv, steps='steps' in sys.argv)
    print(discord.__file__, dict(total), sep='\n')
