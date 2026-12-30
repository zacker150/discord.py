"""A bot that joins a voice channel and hears something, against the voice server of tests/fakes.

The server doesn't encrypt what it says: these tests are about which packets arrive.
"""

import asyncio

import pytest

from fakes.clock import until
from fakes.voice import Call
from test_socket_reader import limit_select

PLAIN = dict(legacy=True, peer_version=0)  # No end-to-end encryption


@pytest.mark.asyncio
@pytest.mark.parametrize('high_descriptor', [False, True])
async def test_a_bot_joins_hears_and_leaves(monkeypatch, high_descriptor):  # SelectLimit
    if high_descriptor:
        limit_select(monkeypatch)
    async with Call(**PLAIN) as call:
        await call.join(reconnect=False, timeout=3)
        assert call.rules.chosen['port'] == call.rules.source[1]
        heard = []
        call.state.add_socket_listener(heard.append)
        for packet in (b'audio 1', b'audio 2'):
            call.say(packet)
        await asyncio.wait_for(until(lambda: len(heard) == 2), 5)
        assert heard == [b'audio 1', b'audio 2']
        await call.bot.disconnect()
        await asyncio.wait_for(until(lambda: not call.reader.is_alive()), 2)


@pytest.mark.asyncio
async def test_a_listener_for_one_packet_hides_it_from_nobody():  # SkippedListener
    async with Call(**PLAIN) as call:
        await call.join(reconnect=False)
        heard = []

        def once(_):
            call.state.remove_socket_listener(once)

        call.state.add_socket_listener(once)
        call.state.add_socket_listener(heard.append)
        for packet in (b'audio 1', b'audio 2'):
            call.say(packet)
        await asyncio.wait_for(until(lambda: b'audio 2' in heard), 5)
        assert heard == [b'audio 1', b'audio 2']
