"""Random traffic over 2 to 5 routes that share buckets, with hashes that come late, change or are missing.

python fuzz.py FIRST RUNS [faults] [maximum] [no-change] [steps]
faults: timeouts, connection resets, 502s and slow bodies too. maximum: max_ratelimit_timeout is 30.
no-change: no route ever names another hash than before. steps: one request is free after each step, see harness.py.
Prints the sums, and the failed calls by what the hashes of the run do. The delays depend only on the run, the call and
the try, so two versions of the library get the same. Run it from the root of the repository, with PYTHONPATH=. to pick
the library.
"""

from __future__ import annotations

import asyncio
import collections
import random
import sys
from typing import Any, Dict

import discord
from discord.http import Route

from harness import FakeDiscord, FakeResponse, bucket_headers, client, run, too_many

PATHS = [
    ('POST', '/channels/{channel_id}/messages'),
    ('GET', '/channels/{channel_id}/pins'),
    ('POST', '/channels/{channel_id}/typing'),
    ('GET', '/channels/{channel_id}/invites'),
    ('PUT', '/channels/{channel_id}/thing'),
]


def scenario(seed: int, faults: bool = False, no_change: bool = False) -> Dict[str, Any]:
    rnd = random.Random(seed)
    s: Dict[str, Any] = {
        'seed': seed,
        'faults': faults,
        'routes': rnd.randint(2, 5),
        'buckets': rnd.randint(1, 2),
        'channels': rnd.randint(1, 3),
        'limit': rnd.choice([1, 2, 5, 5, 10]),
        'window': rnd.choice([1.0, 5.0, 5.0, 0.5]),
        'delays': rnd.choice([(0.01, 0.03), (0.03, 0.03), (0.05, 0.3), (0.02, 1.5), (0.0, 0.0)]),
    }
    s['bucket'] = [rnd.randrange(s['buckets']) for _ in range(s['routes'])]
    # normal: each reply names the hash.  late: the first few don't.  missing: none does.
    # change: the route moves to a bucket of its own.  flip: every second reply names another hash, but it is one bucket.
    modes = ['normal'] * 4 + ['late', 'missing'] + ([] if no_change else ['flip', 'change'])
    s['mode'] = [rnd.choice(modes) for _ in range(s['routes'])]
    s['late'] = rnd.randint(1, 4)
    s['change_at'] = rnd.uniform(1, 15)
    calls = []
    for route in range(s['routes']):
        for channel in range(s['channels']):
            burst = rnd.choice([0.0, 0.0, rnd.uniform(0, 10)])
            calls += [(burst, route, channel) for _ in range(rnd.randint(0, 14))]
            calls += [(rnd.uniform(0, 30), route, channel) for _ in range(rnd.randint(0, 12))]
    calls.sort()
    s['calls'] = [(*call, rnd.uniform(0.05, 12) if faults and rnd.random() < 0.15 else None) for call in calls]
    return s


def fuzz(s: Dict[str, Any], *, maximum: bool = False, steps: bool = False) -> collections.Counter:
    stats: collections.Counter = collections.Counter()

    async def main():
        loop = asyncio.get_running_loop()
        server = FakeDiscord(s['limit'], s['window'], steps=steps)
        replies: collections.Counter = collections.Counter()
        numbers: Dict[Any, int] = {}
        tries: collections.Counter = collections.Counter()

        def serve(url):
            method, path = url.split(' ')
            channel, kind = path.split('/')[2], path.rsplit('/', 1)[1]
            route = next(i for i, (m, p) in enumerate(PATHS) if (m, p.rsplit('/', 1)[1]) == (method, kind))
            bucket, mode, now = s['bucket'][route], s['mode'][route], loop.time()
            if mode == 'change' and now >= s['change_at']:
                bucket = s['buckets']
            left, reset_after, retry_after = server.take((bucket, channel))
            replies[route] += 1
            name = f'B{bucket}' + ('x' if mode == 'flip' and replies[route] % 2 else '')
            headers = bucket_headers(s['limit'], left, reset_after, name)
            if retry_after is not None:
                stats['429'] += 1
                reply = too_many(retry_after, headers)
            else:
                reply = FakeResponse(200, headers, {'ok': True})
            if mode == 'missing' or (mode == 'late' and replies[route] <= s['late']):
                del reply.headers['X-Ratelimit-Bucket']
            return reply

        async def handler(url):
            task = asyncio.current_task()
            tries[task] += 1
            rnd = random.Random(f'{s["seed"]} {numbers[task]} {tries[task]}')
            await asyncio.sleep(rnd.uniform(*s['delays']))
            fault = rnd.random() if s['faults'] else 1.0
            if fault < 0.02:
                raise ConnectionResetError(10054, 'reset before Discord saw it')
            reply = serve(url)
            await asyncio.sleep(rnd.uniform(*s['delays']))
            if fault < 0.04:
                raise ConnectionResetError(10054, 'reset after Discord counted it')
            if fault < 0.09:
                return FakeResponse(502, reply.headers if fault < 0.07 else {}, {})
            if fault < 0.11:
                reply._body_delay = rnd.uniform(0, 2)
            return reply

        http = client(handler, max_ratelimit_timeout=30 if maximum else None)

        async def call(number, when, route, channel, timeout):
            numbers[asyncio.current_task()] = number
            await asyncio.sleep(when)
            try:
                await asyncio.wait_for(http.request(Route(*PATHS[route], channel_id=channel + 1)), timeout)
                stats['ok'] += 1
                stats['seconds until the calls return'] += loop.time() - when
            except discord.HTTPException:
                stats['failed'] += 1
            except Exception as e:
                stats[type(e).__name__] += 1

        await asyncio.gather(*(call(i, *args) for i, args in enumerate(s['calls'])))
        await asyncio.sleep(3000)
        stats['buckets that stay busy'] += sum(not bucket.is_inactive() for bucket in set(http._buckets.values()))

    try:
        run(main)
    except RuntimeError:  # from the clock: no timer is left
        stats['stuck runs'] += 1
    return stats


if __name__ == '__main__':
    first, runs = int(sys.argv[1]), int(sys.argv[2])
    total: collections.Counter = collections.Counter()
    failed: collections.Counter = collections.Counter()
    for seed in range(first, first + runs):
        s = scenario(seed, 'faults' in sys.argv, 'no-change' in sys.argv)
        stats = fuzz(s, maximum='maximum' in sys.argv, steps='steps' in sys.argv)
        total += stats
        failed[' + '.join(sorted({*s['mode']} - {'normal'})) or 'normal only'] += stats['failed']
    names = ['ok', 'failed', '429', 'stuck runs', 'buckets that stay busy', 'seconds until the calls return']
    names += sorted({*total} - {*names})
    print(discord.__file__, {name: round(total[name]) for name in names}, dict(sorted(failed.items())), sep='\n')
