"""How the client becomes ready: READY, the guilds that follow, their events, on_ready, and close() at any moment."""

from __future__ import annotations

import asyncio

from fake_gateway import World, scenario, settle

OTHER_SHARD = 1 << 22  # A guild of shard 1 if there are two shards.


@scenario
async def test_other_shards_go_on_when_one_starts_over():
    """Shard 0 gets a second READY while shard 1 still loads."""
    async with World(shards=2) as w:
        await w.ready(1, shard=0)
        await w.ready(OTHER_SHARD, shard=1)
        await settle()
        await w.ready(1, shard=0)
        await w.guild_create(1, members=1, shard=0)
        await w.guild_create(OTHER_SHARD, members=1, shard=1)
        await asyncio.sleep(60)
        assert w.client.is_ready() and w.count('ready') == 1
        assert w.count('shard_ready', 0) == 1 and w.count('shard_ready', 1) == 1
        assert w.count('guild_available', OTHER_SHARD) == 1
