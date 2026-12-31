"""A bot that joins a voice channel and hears something, against the voice server of tests/fakes.

The server doesn't encrypt what it says: these tests are about which packets arrive.
"""

import asyncio
import threading

import pytest

from fakes.clock import until
from fakes.voice import Call, VoiceServer
from test_socket_reader import limit_select

from discord.voice_state import SocketReader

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


@pytest.mark.asyncio
async def test_a_moved_bot_tells_the_new_server_its_own_answer():  # StaleAnswer
    async with Call(sees_port=1111, **PLAIN) as old, VoiceServer(place=old.place, sees_port=2222, **PLAIN) as new:
        await old.join(reconnect=False)
        assert old.rules.chosen['port'] == 1111
        await asyncio.sleep(0.4)  # The reader finishes its last look at the socket. Nobody listens now.
        # A slow answer makes the bot ask twice, and this is the answer to the second question.
        old.say(old.discovery(old.rules.datagrams[0], old.rules.source)[0])
        await asyncio.sleep(0.1)
        old.client.http.ws_connect = new.connect
        old.queue([new.allocate()])
        await asyncio.wait_for(until(lambda: new.rules.chosen or new.place.violations), 5)
        assert not new.place.violations
        assert new.rules.chosen['port'] == 2222
        await asyncio.wait_for(until(old.bot.is_connected), 5)
        await old.bot.disconnect()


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
    async with Call(wait_reader=False, **PLAIN) as call:
        call.open = False
        with pytest.raises(ConnectionResetError):
            await call.join(reconnect=False)
        late_thread.set()
        await asyncio.wait_for(until(lambda: not call.reader.is_alive()), 2)


@pytest.mark.asyncio
async def test_a_bot_joins_although_the_thread_is_late(late_thread):  # StartupReset
    async with Call(wait_reader=False, **PLAIN) as call:
        joining = asyncio.ensure_future(call.join(reconnect=False, timeout=3))
        try:
            await asyncio.wait_for(call.asked.wait(), 3)
            late_thread.set()
            await joining
            assert call.bot.is_connected()
        finally:
            joining.cancel()
            await asyncio.gather(joining, return_exceptions=True)
