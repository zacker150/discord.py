"""How the client becomes ready: READY, the guilds that follow, their events, on_ready, and close() at any moment."""

from __future__ import annotations

import asyncio


from fakes.clock import fake_clock
from state_world import OTHER_SHARD, World


@fake_clock
async def test_other_shards_go_on_when_one_starts_over():
    """Shard 0 gets a second READY while shard 1 still loads."""
    async with World(1, OTHER_SHARD, shards=2, guild_ready_timeout=20) as w:
        await w.new_session(0)
        await w.up(1, OTHER_SHARD)
        await asyncio.sleep(60)
        assert w.client.is_ready() and w.count('ready') == 1
        assert w.count('shard_ready', 0) == 1 and w.count('shard_ready', 1) == 1
        assert w.count('guild_available', OTHER_SHARD) == 1
