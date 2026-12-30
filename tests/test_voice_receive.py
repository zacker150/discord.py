"""A bot that joins a voice channel and hears something, against the voice server of fake_voice.py."""

import pytest

from fake_voice import FakeCall, VoiceServer, limit_select, until


@pytest.mark.asyncio
@pytest.mark.parametrize('high_descriptor', [False, True])
async def test_a_bot_joins_hears_and_leaves(monkeypatch, high_descriptor):  # SelectLimit
    if high_descriptor:
        limit_select(monkeypatch)
    async with VoiceServer() as server, FakeCall(server) as call:
        await call.join(timeout=3)
        assert server.chosen['port'] == server.bot[1]
        heard = []
        call.state.add_socket_listener(heard.append)
        for packet in (b'audio 1', b'audio 2'):
            server.say(packet)
        assert await until(lambda: len(heard) == 2)
        assert heard == [b'audio 1', b'audio 2']
        await call.bot.disconnect()
        assert await call.ended()


@pytest.mark.asyncio
async def test_a_listener_for_one_packet_hides_it_from_nobody():  # SkippedListener
    async with VoiceServer() as server, FakeCall(server) as call:
        await call.join()
        heard = []

        def once(_):
            call.state.remove_socket_listener(once)

        call.state.add_socket_listener(once)
        call.state.add_socket_listener(heard.append)
        for packet in (b'audio 1', b'audio 2'):
            server.say(packet)
        assert await until(lambda: b'audio 2' in heard)
        assert heard == [b'audio 1', b'audio 2']
