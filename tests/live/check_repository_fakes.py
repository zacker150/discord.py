"""The proxy between the library and the fakes of the library's own tests. The checkout with these fakes also has the
library that they are made for, so this is skipped with others.
"""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

import pytest
import yarl

import discord
from events import Watch
from proxy import DOWN, UP, Proxy, connect_through
from record import Privacy

pytestmark = pytest.mark.asyncio

for folder in (Path(discord.__file__).parents[1] / 'tests', Path(__file__).parents[1]):
    if (folder / 'fake_gateway_server.py').exists() and str(folder) not in sys.path:
        sys.path.append(str(folder))
fake_gateway = pytest.importorskip('fake_gateway_server')


def proxy():
    return Proxy(Watch(Privacy(), 1, {'2': 'owner'}, {'3'}))


async def test_gateway(monkeypatch):
    from fake_gateway_server import IDENTIFY, RESUME, FakeGateway, message_data, until

    async with FakeGateway.run(monkeypatch) as gateway:
        async with proxy() as between:
            client = gateway.client()
            connect_through(between, client.http, 'bot')
            start, first = await gateway.connected(client)

            between.link('bot').cut()  # type: ignore
            second = await gateway.connection(2, login=True)
            assert (first.login, second.login) == (IDENTIFY, RESUME)
            assert first.close_code is None

            await until(lambda: between.link('bot'))
            await between.link('bot').close(4000)  # type: ignore
            third = await gateway.connection(3, login=True)
            assert third.login == RESUME
            await until(lambda: third.session is not None and between.link('bot'))

            # A message that comes late does not confuse the library
            seen = []

            async def on_message(message):
                seen.append(message.content)

            client.on_message = on_message
            with between.hold(lambda message: message.info.get('content') == 'late', seconds=0.2) as hold:
                for content in ('late', 'on time'):
                    await third.session.dispatch('MESSAGE_CREATE', {**message_data(content), 'guild_id': '1'})
                await asyncio.wait_for(hold.done.wait(), 5)
                await until(lambda: len(seen) == 2)
            assert seen == ['on time', 'late']
            assert client.ws.sequence == len(third.session.events)

            await client.close()
            await start
            await until(lambda: not third.open)
            assert third.close_code == 1000


async def test_voice(monkeypatch):
    pytest.importorskip('davey')
    from fake_voice_server import FakeDiscord, until

    async with proxy() as between, FakeDiscord(version=0) as server:
        between.rewrite = lambda url: yarl.URL(str(url).replace('wss://', 'ws://'))
        connect_through(between, server.http, 'bot')
        voice = await server.join()
        link = between.link('bot', 'voice')
        assert link is not None

        async def arrives(there):
            count = len(there.audio)
            started = time.monotonic()
            while len(there.audio) == count and time.monotonic() < started + 1:
                server.bot.send_audio_packet(b'sound', encode=False)
                await asyncio.sleep(0.02)
            return len(there.audio) > count

        assert await arrives(voice)
        link.stall_udp(UP)
        assert not await arrives(voice)
        link.flow_udp()
        assert await arrives(voice)
        assert between.packets['bot', UP] > between.packets['bot', DOWN] >= 1

        link.cut()
        assert await until(lambda: len(server.voices) == 2 and server.bot.is_connected())
        assert await until(lambda: between.link('bot', 'voice'))
        assert await arrives(server.voice)
