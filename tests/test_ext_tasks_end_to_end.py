"""Loops in the cogs of a bot that is connected to a fake Discord on 127.0.0.1."""

from __future__ import annotations

import asyncio

import discord
from discord.ext import commands, tasks
import pytest

from fake_discord import CHANNEL, FakeDiscord


class Bot(commands.Bot):
    def __init__(self, cog):
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__('!', intents=intents, help_command=None, chunk_guilds_at_startup=False, guild_ready_timeout=0)
        self.cog = cog

    async def setup_hook(self):
        await self.add_cog(self.cog(self))

    async def say(self, text):
        await self.get_channel(CHANNEL).send(text)


class Feed(commands.Cog):
    """Says when a run of its loop starts and ends. The loop goes on until somebody ends it."""

    def __init__(self, bot):
        self.bot = bot
        self.feed.start('first')

    async def cog_unload(self):
        self.feed.cancel()

    @tasks.loop(seconds=0.01)
    async def feed(self, run):
        if self.feed.current_loop == 0:
            await self.bot.say(f'{run} run')

    @feed.before_loop
    async def before_feed(self):
        await self.bot.wait_until_ready()

    @feed.after_loop
    async def after_feed(self):
        await self.bot.say('end')

    @commands.command()
    async def refresh(self, ctx):
        self.feed.restart('next')

    @commands.command()
    async def leave(self, ctx):
        self.feed.restart('unwanted')
        await self.bot.remove_cog('Feed')


@pytest.mark.asyncio
async def test_a_loop_ends_with_its_cog(monkeypatch):
    bot = Bot(Feed)
    async with FakeDiscord.run(monkeypatch) as server, server.connected(bot) as discord_:
        await discord_.replied('first run')
        await discord_.message('!refresh', 1)
        await discord_.replied('end', 'next run')
        feed = bot.get_cog('Feed').feed
        await discord_.message('!leave', 1)
        await discord_.replied('end')
        await asyncio.sleep(0.1)
        assert discord_.replies == [] and not feed.is_running(), 'the loop outlived its cog'
