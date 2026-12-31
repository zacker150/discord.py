"""The proxy between the library and the fakes in tests/fakes, whose rules are independent of this program's own fake."""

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

sys.path.append(str(Path(__file__).parents[1]))
from fakes import payloads
from fakes.clock import until
from fakes.gateway import Gateway, Server

pytestmark = pytest.mark.asyncio


def proxy():
    return Proxy(Watch(Privacy(), 1, {'2': 'somebody'}, {'3'}))


async def soon(condition):
    await asyncio.wait_for(until(condition), 10)


async def test_gateway():
    gateway = Gateway(asyncio.get_running_loop().time, [payloads.guild(1, channels=[payloads.channel(3)])])
    client = discord.Client(intents=discord.Intents(guilds=True, guild_messages=True), guild_ready_timeout=0)
    seen = []

    @client.event
    async def on_message(message):
        seen.append(message.id)

    def logins():
        names = ('IDENTIFY', 'READY', 'RESUME', 'RESUMED', 'INVALID_SESSION')
        return [message.what for message in between.log if message.what in names]

    async with proxy() as between, Server(gateway) as server:
        connect_through(between, client.http, 'bot')
        async with server.running(client):
            await soon(client.is_ready)
            first = gateway.connections[0]
            between.link('bot').cut()  # type: ignore
            await soon(lambda: logins() == ['IDENTIFY', 'READY', 'RESUME', 'RESUMED'])
            await soon(lambda: not first.open)

            await between.link('bot').close(4000)  # type: ignore
            await soon(lambda: logins()[4:] == ['RESUME', 'RESUMED'])

            # A message that comes late does not confuse the library
            with between.hold(lambda message: message.info.get('message') == '10', seconds=0.2) as hold:
                for id in (10, 11):
                    message = payloads.message(id, channel_id='3', guild_id='1', author=payloads.user(2))
                    gateway.dispatch('MESSAGE_CREATE', message)
                await server.flush()
                await asyncio.wait_for(hold.done.wait(), 5)
                await soon(lambda: len(seen) == 2)
            assert seen == [11, 10]

            # The numbers still fit, so the fake accepts them in another RESUME
            between.link('bot').cut()  # type: ignore
            await soon(lambda: logins()[6:] == ['RESUME', 'RESUMED'])
            assert len(gateway.sessions) == 1 and len(seen) == 2


async def test_voice():
    pytest.importorskip('davey')
    from fakes.voice import Call

    # Without encryption, because this is about the packets
    async with proxy() as between, Call(peer_version=0, legacy=True) as server:
        between.rewrite = lambda url: yarl.URL(str(url).replace('wss://', 'ws://'))
        server.client.http.ws_connect = server.session.ws_connect
        connect_through(between, server.client.http, 'bot')
        await server.join()
        link = between.link('bot', 'voice')
        assert link is not None

        async def speak():
            # The websocket and the packets are two ways through the proxy, and the fake wants to hear of the audio first
            await server.state.ws.speak()
            await soon(lambda: server.rules.speaking and server.rules.speaking[-1] == 1)

        async def arrives():
            count, started = len(server.rules.audio), time.monotonic()
            while len(server.rules.audio) == count and time.monotonic() < started + 1:
                server.bot.send_audio_packet(b'sound', encode=False)
                await asyncio.sleep(0.02)
            return len(server.rules.audio) > count

        await speak()
        assert await arrives()
        link.stall_udp(UP)
        assert not await arrives()
        link.flow_udp()
        assert await arrives()
        assert between.packets['bot', UP] > between.packets['bot', DOWN] >= 1

        link.cut()
        await soon(lambda: len(server.links) == 2 and server.bot.is_connected() and between.link('bot', 'voice'))
        await speak()
        assert await arrives()
