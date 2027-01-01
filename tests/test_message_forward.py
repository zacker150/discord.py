"""Forwarded messages of a bot that is connected to the fake Discord of tests/fakes."""

from __future__ import annotations

import asyncio
import contextlib
import datetime

import discord
import pytest

from fakes import payloads
from fakes.clock import until
from fakes.gateway import Gateway, Server
from fakes.http import Limits, Rest, server

BOT, GUILD, CHANNEL = 20, 10, 22
SECOND = 1798779044  # 2027-01-01T04:50:44Z


class World:
    def __init__(self):
        me = payloads.member(BOT, user=payloads.user(BOT, bot=True))
        guild = payloads.guild(GUILD, channels=[payloads.channel(CHANNEL)], members=[me])
        intents = discord.Intents.default()
        intents.message_content = True
        content = discord.Intents(message_content=True).value
        self.gateway = Gateway(asyncio.get_running_loop().time, [guild], bot_id=BOT, privileged=content)
        self.sockets = Server(self.gateway)
        self.rest = Rest(gateways=[self.gateway], limits=Limits())
        self.sockets.link(self.rest.store)
        self.client = discord.Client(intents=intents, guild_ready_timeout=0)
        self.micros = 0
        self.received = []

    def now(self):
        return SECOND + self.micros / 1_000_000

    @property
    def channel(self):
        return self.client.get_partial_messageable(CHANNEL, guild_id=GUILD)

    def cached(self, message):
        return discord.utils.get(self.client.cached_messages, id=message.id)

    async def edit(self, message, micros, content='edited'):
        """Edit it so many microseconds after the start, and wait for the event."""
        self.micros = micros
        await message.edit(content=content)
        time = datetime.datetime.fromtimestamp(self.now(), datetime.timezone.utc)
        await asyncio.wait_for(until(lambda: self.cached(message).edited_at == time), 10)

    async def forward(self, message):
        """The snapshot in the reply, and the one in the event."""
        copy = await message.forward(self.channel)
        await asyncio.wait_for(until(lambda: self.cached(copy)), 10)
        return copy.message_snapshots[0], self.cached(copy).message_snapshots[0]


@contextlib.asynccontextmanager
async def connect():
    w = World()
    async with w.sockets, server(w.rest, now=w.now), w.sockets.running(w.client, login=False):
        await asyncio.wait_for(until(w.client.is_ready), 10)
        yield w
    w.rest.assert_clean()


@pytest.mark.asyncio
async def test_original_of_a_forwarded_message():
    async with connect() as w:
        message = await w.channel.send('original')
        for snapshot in await w.forward(message):
            assert snapshot.cached_message is w.cached(message)


@pytest.mark.asyncio
@pytest.mark.parametrize('micros', [219214, 219000, 219999, 999999])
async def test_original_of_a_forwarded_message_that_was_edited(micros):
    """The event of the edit has microseconds. The copy has only the milliseconds, cut off."""
    async with connect() as w:
        message = await w.channel.send('original')
        await w.edit(message, micros)
        for snapshot in await w.forward(message):
            assert snapshot.edited_at is not None and snapshot.edited_at.microsecond == micros // 1000 * 1000
            assert snapshot.cached_message is w.cached(message)


@pytest.mark.asyncio
@pytest.mark.parametrize('first, second', [(219999, 220001), (219214, 220000), (218900, 219214)])
async def test_copy_of_an_earlier_edit(first, second):
    """Both edits have the same text and are less than a millisecond apart, but they aren't the same."""
    async with connect() as w:
        message = await w.channel.send('original')
        await w.edit(message, first)
        copies = await w.forward(message)
        await w.edit(message, second)
        assert [snapshot.cached_message for snapshot in copies] == [None, None]


@pytest.mark.asyncio
async def test_copy_of_an_edit_that_the_bot_has_not_heard_of():
    """Its time in the copy is a microsecond after that of the edit before, which the bot knows."""
    async with connect() as w:
        message = await w.channel.send('original')
        await w.edit(message, 219999)
        w.rest.store.listeners.clear()  # the next events are still on their way
        w.micros = 220001
        await message.edit(content='edited')
        copy = await message.forward(w.channel)
        assert copy.message_snapshots[0].edited_at.microsecond == 220000
        assert copy.message_snapshots[0].cached_message is None


@pytest.mark.asyncio
async def test_copy_from_before_the_first_edit():
    async with connect() as w:
        message = await w.channel.send('same')
        copies = await w.forward(message)
        await w.edit(message, 219214, 'same')
        assert [snapshot.cached_message for snapshot in copies] == [None, None]
        for snapshot in await w.forward(message):
            assert snapshot.cached_message is w.cached(message)
