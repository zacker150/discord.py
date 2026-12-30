"""Loops in the cogs of a bot that is logged in to the fake Discord of tests/fakes, in memory and on virtual time."""

from __future__ import annotations

import asyncio
import contextlib
import time

import discord
from discord.ext import commands, tasks
import pytest

from fakes import payloads
from fakes.clock import fake_clock, until
from fakes.gateway import PRIVILEGED, Gateway, Server
from fakes.http import Rest, memory

BOT, USER, CHANNEL = 900, 5, 10


class Discord:
    """A guild with one channel, in which the bot and a user talk."""

    def __init__(self):
        self.user = payloads.user(USER)
        members = [payloads.member(BOT, user=payloads.user(BOT, bot=True)), payloads.member(USER, user=self.user)]
        guild = payloads.guild(1, channels=[payloads.channel(CHANNEL)], members=members, member_count=2)
        gateway = Gateway(asyncio.get_running_loop().time, [guild], bot_id=BOT, privileged=PRIVILEGED)
        self.rest = Rest(gateways=[gateway])
        self.server = Server(gateway)
        self.server.link(self.rest.store)
        self.rest.store.listeners.append(self.published)
        self.replies = []  # what the bot has said

    def published(self, name, message):
        if name == 'MESSAGE_CREATE' and message['author']['id'] == str(BOT):
            self.replies.append(message['content'])

    @contextlib.asynccontextmanager
    async def connected(self, bot):
        with memory(self.rest):
            async with self.server.running(bot, memory=True, login=False):
                await asyncio.wait_for(until(bot.is_ready), 10)
                yield self
        await self.server.cleanup()

    def message(self, content):
        self.rest.store.write({'content': content}, time.time(), str(CHANNEL), author=self.user)

    async def replied(self, *texts):
        """Wait until the bot has sent as many messages as `texts`, and compare them. Then forget them."""
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(until(lambda: len(self.replies) >= len(texts)), 10)
        assert self.replies == list(texts)
        self.replies.clear()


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


@fake_clock
async def test_a_loop_ends_with_its_cog():
    bot = Bot(Feed)
    async with Discord().connected(bot) as discord_:
        await discord_.replied('first run')
        discord_.message('!refresh')
        await discord_.replied('end', 'next run')
        feed = bot.get_cog('Feed').feed
        discord_.message('!leave')
        await discord_.replied('end')
        await asyncio.sleep(5)
        assert discord_.replies == [] and not feed.is_running(), 'the loop outlived its cog'


class Broken(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.job.start()

    @tasks.loop(seconds=0.01)
    async def job(self):
        await self.bot.say('body')

    @job.before_loop
    async def before_job(self):
        await self.bot.wait_until_ready()
        raise ValueError('no database')

    @job.error
    async def job_error(self, error):
        await self.bot.say(f'{type(error).__name__}: {error}')


@fake_clock
async def test_a_setup_error_reaches_the_error_handler_of_the_cog():
    bot = Bot(Broken)
    async with Discord().connected(bot) as discord_:
        await discord_.replied('ValueError: no database')
        job = bot.get_cog('Broken').job
        with pytest.raises(ValueError, match='no database'):
            await asyncio.wait_for(job.get_task(), 10)
        assert job.failed() and discord_.replies == []
