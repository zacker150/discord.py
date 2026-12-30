"""python stress.py [runs]: random failures and random user calls on three shards of the library in this repository.

Each run then stops the failures, connects every shard and closes the client. It is good if every shard is up on one
connection, start() ran until close() and then returned, and nothing was left behind.
"""

import asyncio
import contextlib
import pathlib
import random
import sys

REPOSITORY = pathlib.Path(__file__).resolve().parents[3]
sys.path[:0] = [str(REPOSITORY), str(REPOSITORY / 'tests')]

import pytest

import discord
from fakes.gateway import Plan
from test_shard_supervisor import Bot, World, ended, is_up, send, until

RECONNECT, INVALID_SESSION = 7, 9
SHARDS = range(3)
FAILURES = [dict(refuse=0), dict(refuse=503), dict(first=4000), dict(login=4000)]


async def user(rng, client):
    for _ in range(12):
        call = getattr(client.get_shard(rng.choice(SHARDS)), rng.choice(['connect', 'reconnect', 'disconnect']))
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(call(), rng.choice([0.001, 0.01, 0.05, 1]))
        await asyncio.sleep(rng.choice([0, 0.005, 0.02]))


async def failures(rng, world):
    for _ in range(25):
        connections = [connection for connection in world.connections if not connection.closed and connection.conn.sent]
        if connections:
            connection = rng.choice(connections)
            kind = rng.choice(['lost', 'closed', RECONNECT, INVALID_SESSION])
            with contextlib.suppress(ConnectionError):
                if kind == 'lost':
                    await connection.abort()
                elif kind == 'closed':
                    connection.conn.close(1000)
                    await connection.flush()
                else:
                    await send(connection, kind, False if kind == INVALID_SESSION else None)
        if rng.random() < 0.4:
            world.server.plans.append(Plan(**rng.choice(FAILURES)))
        await asyncio.sleep(rng.choice([0, 0.005, 0.02]))


async def run(seed, patch):
    rng = random.Random(seed)
    async with World.run(patch) as world:
        client = world.client(Bot, shard_count=len(SHARDS))
        task = world.start(client)
        await until(lambda: all(is_up(world, client, shard) for shard in SHARDS), 'the launch')

        await asyncio.gather(user(rng, client), user(rng, client), failures(rng, world))
        world.server.plans.clear()
        assert not task.done(), f'start() ended by itself: {task.exception()!r}'

        for shard in SHARDS:
            await client.get_shard(shard).connect()
        await until(
            lambda: task.done() or all(is_up(world, client, shard) for shard in SHARDS), 'one connection for each shard'
        )
        assert not task.done(), f'start() ended by itself: {task.exception()!r}'

        await client.close()
        await ended(task, 'start() to return after close()')


def main(runs):
    bad = 0
    for seed in range(runs):
        with pytest.MonkeyPatch.context() as patch:
            try:
                asyncio.run(run(seed, patch))
            except Exception as exc:
                bad += 1
                print(f'run {seed}: {str(exc).splitlines()[0] if str(exc) else repr(exc)}', flush=True)
    print(f'{bad} of {runs} runs had a problem')
    return bad


if __name__ == '__main__':
    print(discord.__file__)
    sys.exit(bool(main(int(sys.argv[1]) if len(sys.argv) > 1 else 20)))
