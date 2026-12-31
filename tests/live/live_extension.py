"""An extension for the scenario messages.commands."""

from __future__ import annotations

import asyncio
from typing import Any

from discord.ext import commands, tasks


class Live(commands.Cog):
    def __init__(self, bot: Any) -> None:
        self.bot = bot
        self.running = 0
        self.most = 0  # commands that ran at once

    async def cog_load(self) -> None:
        self.bot.cogs_loaded.append('loaded')

    async def cog_unload(self) -> None:
        self.tick.cancel()
        self.bot.cogs_loaded.append('unloaded')

    @commands.command()
    @commands.cooldown(2, 60.0, commands.BucketType.channel)
    async def twice(self, context: commands.Context[Any]) -> None:
        await context.send('twice')

    @commands.command()
    @commands.max_concurrency(1, commands.BucketType.channel, wait=True)
    async def one(self, context: commands.Context[Any]) -> None:
        self.running += 1
        self.most = max(self.most, self.running)
        await asyncio.sleep(0.5)
        self.running -= 1
        await context.send('one')

    @tasks.loop(seconds=1.0, count=3)
    async def tick(self) -> None:
        await self.bot.channel('text-1').send('tick')


async def setup(bot: Any) -> None:
    await bot.add_cog(Live(bot))
