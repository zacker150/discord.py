"""What does the measured rule mean for the library's HTTP rate limiter? Runs the real `HTTPClient.request` on a clock that
jumps, against a server that counts by steps like Discord. Sends nothing to Discord.

    PYTHONPATH=<checkout of the library> python simulate.py [--latest-end]

`--latest-end` changes the limiter: it sleeps until the latest end that any reply named, also if that reply came after the sleep
began."""

import asyncio
import json
import math
import random
import selectors
import sys
import time

import discord
from discord.http import HTTPClient, Ratelimit, Route


class Clock(selectors.DefaultSelector):
    now = 1000.0

    def select(self, timeout=None):
        if timeout is None or self.now > 1e6:
            raise RuntimeError('stuck')
        self.now += max(1e-9, timeout)
        return super().select(0)


class Server:
    """`steps`: the measured rule. Otherwise a fixed window of the same length."""

    def __init__(self, steps, limit=5, step=1.0):
        self.steps, self.limit, self.step, self.full, self.used, self.refused = steps, limit, step, 0.0, 0, 0
        self.last = 0.0

    def answer(self, now):
        length, retry = self.limit * self.step, 0.0
        if self.steps:
            full = max(self.full, now) + self.step
            if full > now + length + 0.001:
                retry = max(full - now - length, 0.3)
            else:
                self.full = full
            left = max(math.floor((now + length - self.full) / self.step + 0.001), 0)
        else:
            if now >= self.full:
                self.full, self.used = now + length, 0
            if self.used == self.limit:
                retry = self.full - now
            else:
                self.used += 1
            left = self.limit - self.used
        headers = {
            'X-Ratelimit-Limit': f'{self.limit}',
            'X-Ratelimit-Remaining': f'{left}',
            'X-Ratelimit-Reset': f'{self.full + 1.7e9:.3f}',
            'X-Ratelimit-Reset-After': f'{self.full - now:.3f}',
            'X-Ratelimit-Bucket': 'b',
            'Via': '1.1 google',
            'content-type': 'application/json',
        }
        self.refused += retry > 0
        self.last = self.last if retry else now
        return Response(429 if retry else 200, headers, {'retry_after': retry, 'global': False})


class Response:
    reason = 'simulated'

    def __init__(self, status, headers, body):
        self.status, self.headers, self.body = status, headers, body

    async def text(self, encoding='utf-8'):
        return json.dumps(self.body)


class Session:
    closed = False

    def __init__(self, server, rnd):
        self.server, self.rnd = server, rnd

    def request(self, *args, **kwargs):
        return self

    async def __aenter__(self):
        # The measured requests took 0.15 to 0.4 s
        await asyncio.sleep(self.rnd.uniform(0.05, 0.15))
        reply = self.server.answer(time.monotonic())
        await asyncio.sleep(self.rnd.uniform(0.1, 0.25))
        return reply

    async def __aexit__(self, *args):
        pass


def run(steps, starts, seed, limit=5, step=1.0):
    """One run: 429s, failed calls, seconds until the last request was accepted, mean seconds per call."""
    clock = Clock()
    loop = asyncio.SelectorEventLoop(clock)
    loop.time = lambda: clock.now
    real, time.monotonic = time.monotonic, loop.time
    rnd = random.Random(seed)
    server = Server(steps, limit, step)

    async def main():
        http = HTTPClient(loop)
        http._HTTPClient__session = Session(server, rnd)
        http._global_over = asyncio.Event()
        http._global_over.set()
        begin, took, failed = loop.time(), [], 0

        async def call(start):
            nonlocal failed
            await asyncio.sleep(start)
            try:
                await http.request(Route('POST', '/channels/{channel_id}/messages', channel_id=1))
            except discord.HTTPException:
                failed += 1
            took.append(loop.time() - begin - start)

        await asyncio.gather(*(call(start) for start in starts(rnd)))
        return server.refused, failed, server.last - begin, sum(took) / len(took)

    try:
        return loop.run_until_complete(main())
    finally:
        time.monotonic = real
        loop.close()


def sleep_until_latest_end():
    """Keep the latest end that a reply named, and look again at the end of the sleep if a later one came."""
    update = Ratelimit.update

    def keep_latest(self, response, **options):
        before = self.expires
        update(self, response, **options)
        if before and before > self.expires:
            self.expires, self.reset_after = before, before - self._loop.time()

    async def sleep_to_the_end(self):
        async with self._sleeping:
            end = self._loop.time() + self.reset_after
            while self._loop.time() < end:
                await asyncio.sleep(end - self._loop.time())
                end = max(end, self.expires or 0)
        self.reset()
        self._wake(self.remaining)

    Ratelimit.update, Ratelimit._refresh = keep_latest, sleep_to_the_end


LOADS = {
    '12 requests at once': lambda rnd: [0] * 12,
    '30 requests at once': lambda rnd: [0] * 30,
    '60 requests spread over 60 s': lambda rnd: [rnd.random() * 60 for _ in range(60)],
    '40 requests spread over 60 s': lambda rnd: [rnd.random() * 60 for _ in range(40)],
}


def report(name, *args, runs=100):
    results = [run(*args[:2], seed, *args[2:]) for seed in range(runs)]
    refused, failed, last, took = (sum(column) / runs for column in zip(*results))
    print(f'  {name}: {refused:5.1f} 429s, {failed:.2f} failed, last accepted after {last:5.1f} s, mean call {took:5.1f} s')


if __name__ == '__main__':
    print(discord.__file__)
    if '--latest-end' in sys.argv:
        sleep_until_latest_end()
    for load, starts in LOADS.items():
        report(f'{load:30} 5, steps of 1 s ', True, starts)
        report(f'{load:30} 5, window of 5 s', False, starts)
    for limit, step in ((5, 0.4), (1, 0.25), (1, 3), (5, 4), (2, 30)):
        report(f'{"12 requests at once":30} {limit}, steps of {step} s', True, LOADS['12 requests at once'], limit, step)
