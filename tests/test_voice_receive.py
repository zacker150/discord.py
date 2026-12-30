"""A bot that joins a voice channel and hears something, against the voice server of fake_voice.py."""

import asyncio
import threading

import pytest

from fake_voice import FakeCall, VoiceServer, limit_select, until

from discord.voice_state import SocketReader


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


@pytest.mark.asyncio
async def test_a_moved_bot_tells_the_new_server_its_own_answer():  # StaleAnswer
    async with VoiceServer(sees_port=1111) as old, VoiceServer(sees_port=2222) as new, FakeCall(old) as call:
        await call.join()
        assert old.chosen['port'] == 1111
        await asyncio.sleep(0.4)  # The reader finishes its last look at the socket. Nobody listens now.
        # A slow answer makes the bot ask twice, and this is the answer to the second question.
        old.answer()
        await asyncio.sleep(0.1)
        await call.use(new)
        assert await until(lambda: new.chosen)
        assert new.chosen['port'] == 2222
        assert await until(call.bot.is_connected)


@pytest.fixture
def late_thread(monkeypatch):
    """The reader's thread starts, but the OS lets it run only once this event is set."""
    go = threading.Event()
    run = SocketReader.run

    def late(self):
        go.wait(10)
        run(self)

    monkeypatch.setattr(SocketReader, 'run', late)
    yield go
    go.set()


@pytest.mark.asyncio
async def test_a_failed_join_leaves_no_thread_behind(late_thread):  # StartupReset
    async with FakeCall(None) as call:
        with pytest.raises(ConnectionResetError):
            await call.join()
        late_thread.set()
        assert await call.ended()


@pytest.mark.asyncio
async def test_a_bot_joins_although_the_thread_is_late(late_thread):  # StartupReset
    async with VoiceServer() as server, FakeCall(server) as call:
        joining = asyncio.ensure_future(call.join(timeout=3))
        try:
            await asyncio.wait_for(server.asked.wait(), 3)
            late_thread.set()
            await joining
            assert call.bot.is_connected()
        finally:
            joining.cancel()
            await asyncio.gather(joining, return_exceptions=True)
