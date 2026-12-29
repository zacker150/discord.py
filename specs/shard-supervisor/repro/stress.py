"""python stress.py [runs]: random failures and random user calls on three shards, against the installed library.

Each run then stops the failures, connects every shard and closes the bot. It is good if every shard is up with one
socket, no shard ever had two, and connect() ran until close() and then returned with every socket closed.
"""

import asyncio
import contextlib
import random
import sys

import discord
from harness import running


class Patch:
    setattr = staticmethod(setattr)


async def user(rng, bot):
    for _ in range(12):
        call = getattr(bot.get_shard(rng.randrange(3)), rng.choice(['connect', 'reconnect', 'disconnect']))
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(call(), rng.choice([0.001, 0.01, 0.05, 1]))
        await asyncio.sleep(rng.choice([0, 0.005, 0.02]))


async def failures(rng, server):
    for _ in range(25):
        live = [c for c in server.connections if c.live]
        if live:
            connection = rng.choice(live)
            kind = rng.choice(['lost', 'closed', 'RECONNECT', 'INVALID_SESSION'])
            with contextlib.suppress(ConnectionError):
                if kind == 'lost':
                    await connection.drop()
                elif kind == 'closed':
                    await connection.drop(1000)
                elif kind == 'RECONNECT':
                    await connection.send(7)
                else:
                    await connection.send(9, False)
        server.drop_before_hello += rng.random() < 0.2
        server.drop_logins += rng.random() < 0.2
        await asyncio.sleep(rng.choice([0, 0.005, 0.02]))


async def run(seed):
    rng = random.Random(seed)
    problems = []
    async with running(Patch, shards=3) as (server, bot, _, task):
        await asyncio.gather(user(rng, bot), user(rng, bot), failures(rng, server))
        server.drop_before_hello = server.drop_logins = 0
        if task.done():
            problems.append(f'connect() ended by itself: {task.exception()!r}')
        else:
            for shard in range(3):
                await bot.get_shard(shard).connect()
            for _ in range(400):
                down = [s for s in range(3) if len(server.live(s)) != 1 or bot.get_shard(s).is_closed()]
                if not down:
                    break
                await asyncio.sleep(0.01)
            else:
                problems.append(f'shards {down} did not come back')
        crowded = [s for s in range(3) if server.most_live[s] > 1]
        if crowded:
            problems.append(f'shards {crowded} had more than one live socket')
        await bot.close()
        await asyncio.wait([task], timeout=2)
        if not task.done():
            problems.append('connect() did not end after close()')
        await asyncio.sleep(0.05)
        if any(c.live for c in server.connections):
            problems.append('close() left a socket open')
    return problems


async def main(runs):
    bad = 0
    for seed in range(runs):
        problems = await run(seed)
        bad += bool(problems)
        for problem in problems:
            print(f'run {seed}: {problem}', flush=True)
    print(f'{bad} of {runs} runs had a problem')
    return bad


if __name__ == '__main__':
    print(discord.__file__)
    sys.exit(bool(asyncio.run(main(int(sys.argv[1]) if len(sys.argv) > 1 else 20))))
