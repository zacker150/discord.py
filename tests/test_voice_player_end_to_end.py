"""A bot that plays audio in a call: a real websocket and real UDP to a voice server on 127.0.0.1, and a real child process.

Three things are fake: the main gateway, libopus, and ffmpeg, for which a Python program stands in.
"""

import asyncio
import json
import shlex
import socket
import sys
import time
import types
from unittest.mock import Mock

import aiohttp
import nacl.secret
import pytest
from aiohttp import web

import discord
from discord import opus
from discord.http import HTTPClient
from discord.voice_client import VoiceClient

from audio_rig import HANG, PATIENCE, Encoder

IDENTIFY, SELECT_PROTOCOL, READY, HEARTBEAT, SESSION_DESCRIPTION, SPEAKING, HEARTBEAT_ACK, HELLO = 0, 1, 2, 3, 4, 5, 6, 8
MODE = 'aead_xchacha20_poly1305_rtpsize'
KEY = bytes(range(32))


async def until(condition, timeout=PATIENCE):
    """Whether `condition` became true in time."""
    deadline = time.monotonic() + timeout
    while not condition() and time.monotonic() < deadline:
        await asyncio.sleep(0.005)
    return condition()


class VoiceServer(asyncio.DatagramProtocol):
    """Use it with `async with`. It decrypts what it hears, and refuses the next `refuse` websockets."""

    def __init__(self):
        self.sockets = []
        self.refuse = self.refused = 0
        self.speaking = []  # What the bot said about itself on the newest websocket
        self.heard = []  # The first byte of each frame, which tells the sources apart
        self.nonces = []

    async def __aenter__(self):
        app = web.Application()
        app.router.add_get('/', self.serve)
        self.runner = web.AppRunner(app, shutdown_timeout=1)
        await self.runner.setup()
        listener = socket.socket()
        listener.bind(('127.0.0.1', 0))
        await web.SockSite(self.runner, listener).start()
        self.endpoint = f'127.0.0.1:{listener.getsockname()[1]}'
        loop = asyncio.get_running_loop()
        self.udp, _ = await loop.create_datagram_endpoint(lambda: self, local_addr=('127.0.0.1', 0))
        return self

    async def __aexit__(self, *_):
        self.udp.close()
        await self.runner.cleanup()

    def datagram_received(self, data, addr):
        if data[1] == 1:  # IP discovery
            reply = bytearray(74)
            reply[1], reply[3] = 2, 70
            reply[8:17] = b'127.0.0.1'
            reply[-2:] = addr[1].to_bytes(2, 'big')
            self.udp.sendto(bytes(reply), addr)
            return
        header, body, nonce = data[:12], data[12:-4], data[-4:]
        self.nonces.append(nonce)
        self.heard.append(nacl.secret.Aead(KEY).decrypt(body, header, nonce + bytes(20))[0])

    async def serve(self, request):
        if self.refuse:
            self.refuse -= 1
            self.refused += 1
            return web.Response(status=503)
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.sockets.append(ws)
        self.speaking = []

        async def send(op, data):
            await ws.send_str(json.dumps({'op': op, 'd': data}))

        await send(HELLO, {'heartbeat_interval': 41250})
        async for message in ws:
            frame = json.loads(message.data)
            if frame['op'] == HEARTBEAT:
                await send(HEARTBEAT_ACK, frame['d'])
            elif frame['op'] == IDENTIFY:
                host, port = self.udp.get_extra_info('sockname')
                await send(READY, {'ssrc': 1, 'ip': host, 'port': port, 'modes': [MODE]})
            elif frame['op'] == SELECT_PROTOCOL:
                await send(SESSION_DESCRIPTION, {'mode': MODE, 'secret_key': list(KEY), 'dave_protocol_version': 0})
            elif frame['op'] == SPEAKING:
                self.speaking.append(frame['d']['speaking'])
        return ws

    async def hears(self, value, frames=5):
        """Whether these frames arrive from now on."""
        mark = len(self.heard)
        return await until(lambda: self.heard[mark:].count(value) >= frames, HANG)


class Call:
    """The main gateway, and one bot that it places on the voice server. Use it with `async with`."""

    def __init__(self, server):
        self.server = server
        self.ended = []  # What the after callbacks got

    async def __aenter__(self):
        loop = asyncio.get_running_loop()
        self.http = HTTPClient(loop)
        self.http._HTTPClient__session = aiohttp.ClientSession()
        connect = self.http.ws_connect
        # The library always asks for TLS.
        self.http.ws_connect = lambda url, **kwargs: connect(url.replace('wss://', 'ws://'), **kwargs)
        guild = types.SimpleNamespace(id=1, me=types.SimpleNamespace(voice=None), voice_client=None)
        guild.change_voice_state = self.change_voice_state
        channel = types.SimpleNamespace(id=10, guild=guild, _get_voice_client_key=lambda: (1, 'guild_id'))
        guild.get_channel = lambda _: channel
        connection = Mock(loop=loop, user=types.SimpleNamespace(id=42), http=self.http)
        self.bot = VoiceClient(Mock(_connection=connection, loop=loop), channel)
        await self.bot.connect(reconnect=True, timeout=PATIENCE)
        return self

    async def __aexit__(self, *_):
        try:
            await self.bot.disconnect(force=True)
        finally:
            await self.http._HTTPClient__session.close()

    async def change_voice_state(self, *, channel, **_):
        asyncio.ensure_future(self.placed() if channel is not None else self.left())

    async def left(self):
        await self.bot.on_voice_state_update({'channel_id': None})

    async def placed(self):
        await self.bot.on_voice_state_update({'channel_id': '10', 'session_id': 's'})
        await self.bot.on_voice_server_update({'token': 't', 'guild_id': '1', 'endpoint': self.server.endpoint})

    def play(self, source, then=None):
        def after(error):  # On the thread of the player, as bots do it
            self.ended.append(error)
            if then is not None:
                self.play(then)

        self.bot.play(source, after=after)


@pytest.fixture(autouse=True)
def quick_and_without_libopus(monkeypatch):
    monkeypatch.setattr(opus, 'Encoder', Encoder)
    monkeypatch.setattr('discord.voice_state.ExponentialBackoff.delay', lambda _: 0.01)


def ffmpeg(code):
    code = 'import os,sys,time;out=sys.stdout.buffer;' + code
    return discord.FFmpegPCMAudio('audio.mp3', executable=sys.executable, before_options='-S -c ' + shlex.quote(code))


def endless(value):
    """Audio whose frames consist of this byte."""
    return ffmpeg(f'\nwhile True: out.write(bytes([{value}])*3840)')


# ReconnectWait: the connection is lost during playback, and the first attempt to reconnect fails.


@pytest.mark.asyncio
async def test_a_bot_plays_pauses_reconnects_stops_and_plays_the_next_source():
    async with VoiceServer() as server, Call(server) as call:
        first, second, third = endless(1), endless(2), endless(3)
        processes = [source._process for source in (first, second, third)]
        call.play(first, then=second)
        assert await server.hears(1)
        assert server.speaking[-1] == 1

        call.bot.pause()
        assert await until(lambda: server.speaking[-1] == 0)
        assert call.bot.is_paused() and not call.bot.is_playing()
        call.bot.resume()
        assert await server.hears(1)
        assert server.speaking[-1] == 1

        server.refuse = 1
        await server.sockets[-1].close(code=4006)
        assert await until(lambda: len(server.sockets) == 2)
        assert server.refused == 1
        assert await server.hears(1), f'reconnecting ended playback: after got {call.ended}'
        assert await until(lambda: server.speaking[-1:] == [1])

        call.bot.stop()
        assert await server.hears(2), 'the source that after plays is not heard'
        assert call.ended == [None]
        assert await until(lambda: processes[0].poll() is not None)
        assert call.bot.is_playing()

        call.bot.stop()
        call.play(third)
        assert await server.hears(3)
        assert await until(lambda: call.ended == [None, None])
        assert await until(lambda: server.speaking[-1] == 1)

        await call.bot.disconnect()
        assert await until(lambda: call.ended == [None, None, None])
        assert await until(lambda: all(process.poll() is not None for process in processes))
        assert not call.bot.is_playing()


# StuckRead: ffmpeg stalls.


@pytest.mark.asyncio
async def test_a_bot_goes_on_after_a_stream_that_stalled():
    async with VoiceServer() as server, Call(server) as call:
        stalled = ffmpeg('out.write(bytes([1])*3840*5);out.flush();time.sleep(60)')
        process, read, reads = stalled._process, stalled.read, []

        def count():
            reads.append(1)
            return read()

        stalled.read = count
        call.play(stalled, then=endless(2))
        assert await server.hears(1)
        assert await until(lambda: len(reads) == 6)  # The player waits for a frame that doesn't come.
        call.bot.stop()
        heard = await server.hears(2)
        gone = process.poll() is not None
        process.kill()
        assert heard and gone, 'the stalled stream blocks the bot'
        assert call.ended == [None]


# ExitRace: ffmpeg fails.


@pytest.mark.asyncio
async def test_a_bot_hears_about_a_failure_and_goes_on():
    async with VoiceServer() as server, Call(server) as call:
        failing = ffmpeg('out.write(bytes([1])*3840*5);out.flush();os.close(1);time.sleep(1);os._exit(1)')
        call.play(failing, then=endless(2))
        assert await server.hears(2)
        assert isinstance(call.ended[0], discord.FFmpegProcessError), f'after got {call.ended[0]!r}'
        assert len(set(server.nonces)) == len(server.nonces)
