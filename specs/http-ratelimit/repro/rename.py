"""Discord gives a bucket a new hash, once, while 4 routes share it. Prints failed calls, 429s, hangs and lost tokens.

At a random moment every reply begins to name the new hash. Each route sends 8 calls at once within 3 s of that moment, and
10 more at random times in 30 s. The bucket allows 5 per 5 s.

python rename.py [RUNS] [steps]
RUNS: 200 if left out. steps: one request is free after each step, see harness.py.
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

ROUTES = [SEND, PINS, TYPING, ('GET', '/channels/{channel_id}/invites')]


def rename(seed: int, *, steps: bool = False) -> collections.Counter:
    rnd = random.Random(seed)
    stats: collections.Counter = collections.Counter()

    async def main():
        loop = asyncio.get_running_loop()
        change = rnd.uniform(5, 15)
        server = FakeDiscord(5, 5, steps=steps)
        server.bucket_of = lambda url: ('OLD' if loop.time() < change else 'NEW', 'channel 1')  # type: ignore

        async def handler(url):
            await asyncio.sleep(rnd.uniform(0.02, 0.3))
            reply = server.handle(url)
            await asyncio.sleep(rnd.uniform(0.02, 0.3))
            return reply

        http = client(handler)

        async def call(route, when):
            await asyncio.sleep(when)
            try:
                await http.request(Route(*route, channel_id=1))
                stats['ok'] += 1
            except discord.HTTPException:
                stats['failed'] += 1

        calls = []
        for route in ROUTES:
            burst = change + rnd.uniform(-3, 3)
            calls += [call(route, burst) for _ in range(8)] + [call(route, rnd.uniform(0, 30)) for _ in range(10)]
        tasks = [asyncio.create_task(c) for c in calls]
        _, pending = await asyncio.wait(tasks, timeout=3600)
        stats['calls that wait forever'] += len(pending)
        for task in pending:
            task.cancel()
        await asyncio.sleep(1000)
        stats['tokens counted for good'] += sum(bucket.outgoing for bucket in set(http._buckets.values()))
        stats['429'] += server.count('429')

    run(main)
    return stats


if __name__ == '__main__':
    runs = next((int(arg) for arg in sys.argv[1:] if arg != 'steps'), 200)
    total = sum((rename(seed, steps='steps' in sys.argv) for seed in range(runs)), collections.Counter())
    names = ('ok', 'failed', '429', 'calls that wait forever', 'tokens counted for good')
    print(discord.__file__, {name: total[name] for name in names}, sep='\n')
