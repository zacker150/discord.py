"""Every bug in ../README.md, on the real library. Each test asserts the right behavior, so it fails today.

`test_the_fake_works` passes, and `test_oldpython` only fails on Python 3.10.

    .venv/Scripts/python -m pytest -q specs/voice-client-api/repro/repro.py -p no:cacheprovider
"""

import asyncio
import os
import sys
import threading

import pytest

sys.path.insert(0, os.path.dirname(__file__))

from discord import ClientException  # noqa: E402
from discord.voice_state import ConnectionFlowState  # noqa: E402
from fake_discord import A, B, outcome, quiet, running, until  # noqa: E402

pytestmark = pytest.mark.asyncio


def is_cancelled(exc):
    return isinstance(exc, asyncio.CancelledError)


@pytest.mark.parametrize('when', ['before it starts', 'while joining', 'as it finishes'])
async def test_cancel(when):
    async with running() as discord:
        threads = set(threading.enumerate())
        if when == 'as it finishes':
            joining = asyncio.ensure_future(discord.a.connect(timeout=0.5))
            # The library's own task ends in this turn of the loop. The caller hears of it in the next one.
            discord.on_handshake = lambda: asyncio.get_running_loop().call_soon(joining.cancel)
        else:
            joining = asyncio.ensure_future(discord.a.connect(timeout=0.5))
            await asyncio.sleep(0 if when == 'before it starts' else 0.005)
            joining.cancel()
        error = await outcome(joining)
        if when == 'as it finishes' and error is None:
            assert discord.served(discord.registered)  # It had finished.
            return
        assert is_cancelled(error)
        await quiet(discord)
        assert discord.registered is None
        assert discord.place is None
        await until(lambda: set(threading.enumerate()) <= threads)
        await discord.a.connect(timeout=0.5)


async def test_restart():
    async with running() as discord:
        discord.gates['handshake'].clear()
        joining = asyncio.ensure_future(discord.a.connect(timeout=1))
        await until(lambda: discord.sockets)
        discord.move(B)
        await asyncio.sleep(0.05)
        discord.gates['handshake'].set()
        assert await outcome(joining) is None  # Nobody cancelled it.
        assert discord.served(discord.registered)


@pytest.mark.parametrize('during', ['retry', 'open'])
async def test_joining(during):
    async with running() as discord:
        if during == 'retry':
            discord.rejections = 1
        else:
            discord.gates['open'].clear()
        joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=5)))
        if during == 'retry':
            await until(lambda: discord.ops == [A, None])
        else:
            await until(lambda: discord.registered and discord.registered._connection.state.name == 'got_both_voice_updates')
        await discord.registered.disconnect(force=True)
        discord.gates['open'].set()
        discord.ops.clear()
        await asyncio.sleep(2.2)
        assert A not in discord.ops
        assert joining.done()


async def test_handler():
    async with running() as discord:
        discord.gates['handshake'].clear()
        asyncio.ensure_future(outcome(discord.a.connect(timeout=0.5)))
        await until(lambda: discord.sockets)
        discord.gates['close'].clear()
        discord.closes_moved_sockets = False
        discord.move(B)
        await quiet(discord)  # The library is closing the socket, to start over.
        await discord.registered.disconnect(force=True)
        discord.ops.clear()
        discord.gates['close'].set()
        await asyncio.sleep(0.1)
        assert discord.ops == []


async def test_handler_after_a_second_move():
    async with running() as discord:
        discord.closes_moved_sockets = False
        discord.gates['handshake'].clear()
        discord.gates['close'].clear()
        asyncio.ensure_future(outcome(discord.a.connect(timeout=0.5)))
        await until(lambda: discord.sockets)
        discord.move(B)  # Its handler closes the websocket, which takes a while.
        await quiet(discord)
        discord.gates['handshake'].set()
        discord.move(A)
        await until(lambda: discord.registered and discord.served(discord.registered))
        discord.gates['close'].set()  # The first handler goes on, but there's nothing left to do.
        await asyncio.sleep(0.7)
        assert discord.registered and discord.served(discord.registered)


async def test_force():
    async with running() as discord:
        vc = await discord.a.connect(timeout=0.3)
        discord.gates['open'].clear()
        discord.sockets[-1].end(1006)
        await until(lambda: not vc.is_connected(), 5)
        await vc.disconnect()
        assert discord.registered is None
        await asyncio.sleep(0.1)
        assert discord.place is None
        assert vc._connection._runner.done()


async def test_evict_with_an_old_client():
    async with running() as discord:
        old = await discord.a.connect(timeout=0.5)
        await old.disconnect()
        new = await discord.a.connect(timeout=0.5)
        await old.disconnect()
        assert discord.registered is new


async def test_evict_by_force():
    async with running() as discord:
        old = await discord.a.connect(timeout=0.5)
        await old.disconnect()
        new = await discord.a.connect(timeout=0.5)
        await old.disconnect(force=True)
        await asyncio.sleep(0.1)
        assert discord.registered is new and discord.served(new)


async def test_evict_when_two_tasks_disconnect():
    async with running() as discord:
        vc = await discord.a.connect(timeout=0.5)

        async def restart():
            await vc.disconnect()
            return await discord.a.connect(timeout=0.5)

        new, _ = await asyncio.gather(restart(), vc.disconnect(force=True), return_exceptions=True)
        assert discord.registered is not None
        assert discord.registered is new


@pytest.mark.parametrize('why', ['timeout', 'rejected'])
async def test_stale(why):
    async with running() as discord:
        if why == 'timeout':
            discord.gates['handshake'].clear()
        else:
            discord.rejections = 1
        failure = await outcome(discord.a.connect(timeout=0.2, reconnect=False))
        assert failure is not None
        discord.gates['handshake'].set()
        assert await outcome(discord.a.connect(timeout=0.5)) is None


async def test_known_limit():
    """Passes with the fixes. Discord's events don't say which client they are for. Today, `stale` breaks the retry too."""
    async with running(latency=0.05) as discord:
        vc = await discord.a.connect(timeout=0.5)
        discord.ops.clear()
        discord.sockets[-1].end(1006)
        await until(lambda: discord.ops == [None, A], 5)  # It has left and joined again, and heard of neither.
        await vc.disconnect(force=True)
        # It gets the answers to the old client's join and leave, so this attempt fails.
        assert await outcome(discord.a.connect(timeout=0.5)) is not None
        await discord.a.connect(timeout=0.5)


async def test_swallow():
    async with running(latency=0.1) as discord:
        vc = await discord.a.connect(timeout=1)
        leaving = asyncio.ensure_future(vc.disconnect())
        await asyncio.sleep(0.02)
        leaving.cancel()
        assert is_cancelled(await outcome(leaving))


async def test_oldpython():
    """Only fails on Python 3.10."""
    async with running() as discord:
        vc = await discord.a.connect(timeout=0.1)
        discord.reads = False
        assert await outcome(vc.disconnect()) is None
        assert discord.registered is None


async def test_silent():
    async with running() as discord:
        vc = await discord.a.connect(timeout=0.5)
        discord.ignore_joins = True
        assert isinstance(await outcome(vc.move_to(discord.b, timeout=0.05)), asyncio.TimeoutError)


async def test_movestate_cancelled():
    async with running() as discord:
        vc = await discord.a.connect(timeout=0.5)
        discord.ignore_joins = True
        await outcome(asyncio.wait_for(vc.move_to(discord.b), 0.05))
        await asyncio.sleep(0.2)
        assert discord.sockets[-1].healthy
        assert vc.is_connected()


async def test_movestate_old_socket_left_open():
    async with running() as discord:
        vc = await discord.a.connect(timeout=0.5)
        discord.closes_moved_sockets = False
        await outcome(vc.move_to(discord.b, timeout=0.3))
        await asyncio.sleep(0.2)
        assert discord.served(vc)


async def test_arrive():
    async with running(latency=0.05) as discord:
        vc = await discord.a.connect(timeout=0.5)
        discord.ignore_joins = True
        first = asyncio.ensure_future(vc.move_to(discord.b, timeout=0.05))
        await asyncio.sleep(0.02)
        second = asyncio.ensure_future(outcome(vc.move_to(discord.b, timeout=0.3)))
        await outcome(first)
        await asyncio.sleep(0.02)
        # The first one gave up and put the state back to connected, in the old channel.
        assert not second.done()


async def test_pending():
    async with running(latency=0.05) as discord:
        vc = await discord.a.connect(timeout=0.5)
        first = asyncio.ensure_future(outcome(vc.move_to(discord.b)))
        await asyncio.sleep(0.01)
        await outcome(vc.move_to(discord.a, timeout=0.5))
        await asyncio.sleep(0.5)
        assert discord.place == A
        first.cancel()


async def test_gone_while_moving():
    async with running() as discord:
        vc = await discord.a.connect(timeout=0.5)
        discord.ignore_joins = True
        moving = asyncio.ensure_future(outcome(vc.move_to(discord.b, timeout=None)))
        await asyncio.sleep(0.02)
        discord.kick()
        await asyncio.sleep(0.5)
        assert discord.registered is None
        assert moving.done()


async def test_gone_before_moving():
    async with running(latency=0.05) as discord:
        vc = await discord.a.connect(timeout=0.5)
        leaving = asyncio.ensure_future(vc.disconnect())
        await asyncio.sleep(0.01)
        assert isinstance(await outcome(vc.move_to(discord.b, timeout=0.3)), ClientException)
        await leaving
        assert discord.place is None


async def test_clock():
    async with running() as discord:
        vc = await discord.a.connect(timeout=0.5)
        discord.ignore_joins = True
        moving = asyncio.ensure_future(outcome(vc.move_to(discord.b, timeout=0.2)))
        states = [ConnectionFlowState.got_voice_state_update, ConnectionFlowState.set_guild_voice_state]
        for i in range(10):  # What a reconnect that keeps failing does.
            await asyncio.sleep(0.1)
            vc._connection.state = states[i % 2]
        assert moving.done()


async def test_channel():
    async with running() as discord:
        vc = await discord.a.connect(timeout=0.5)
        discord.gates['open'].clear()
        discord.move(B)
        await until(lambda: vc._connection.state.name == 'got_voice_server_update')
        discord.ops.clear()
        discord.move(A)
        await asyncio.sleep(0.05)
        discord.gates['open'].set()
        await asyncio.sleep(0.3)
        assert B not in discord.ops
        assert discord.place == A


@pytest.mark.parametrize('moves', ['one after the other', 'at once'])
async def test_rejoin(moves):
    async with running(latency=0.02) as discord:
        discord.gates['handshake'].clear()
        asyncio.ensure_future(outcome(discord.a.connect(timeout=5)))
        await until(lambda: discord.sockets)
        discord.move(B)
        if moves == 'at once':
            discord.move(A)
        await asyncio.sleep(0.5)
        discord.gates['handshake'].set()
        await asyncio.sleep(0.5)
        assert discord.ops == [A]  # Discord has moved the bot already, so there's nothing to ask for.
        assert discord.served(discord.registered)


async def test_late():
    async with running() as discord:
        vc = await discord.a.connect(timeout=0.5)
        discord.closes_moved_sockets = False
        discord.gates['close'].clear()
        discord.token += 1
        discord.event('server', discord.token)
        discord.event('server', discord.token)
        await until(lambda: len(discord.sockets) >= 2 and vc.is_connected())
        discord.gates['close'].set()  # The old server answers the close.
        await asyncio.sleep(0.2)
        assert discord.sockets[-1].healthy
        assert vc.is_connected()


async def test_early_join():
    async with running() as discord:
        discord.gates['sent'].clear()
        joining = asyncio.ensure_future(outcome(discord.a.connect(timeout=0.5)))
        await until(lambda: discord.ops)
        await quiet(discord)
        discord.gates['sent'].set()
        assert await joining is None


async def test_early_leave():
    async with running() as discord:
        vc = await discord.a.connect(timeout=0.5)
        discord.ops.clear()
        discord.gates['sent'].clear()
        discord.sockets[-1].end(1006)
        await until(lambda: discord.ops == [None], 5)
        await quiet(discord)
        discord.gates['sent'].set()
        await asyncio.sleep(0.2)
        assert discord.registered is vc
        assert discord.served(vc)


async def test_shutdown():
    async with running() as discord:
        await discord.a.connect(timeout=1)
        discord.reads = False  # Ctrl+C has cancelled the task that reads the gateway.
        loop = asyncio.get_running_loop()
        started = loop.time()
        await discord.client.close()
        assert loop.time() - started < 0.5


async def test_the_fake_works():
    """The one test that must pass: connect, move, reconnect, disconnect, connect again."""
    async with running() as discord:
        vc = await discord.a.connect(timeout=0.5)
        assert discord.served(vc)
        await vc.move_to(discord.b, timeout=0.5)
        assert discord.served(vc) and discord.place == B
        discord.sockets[-1].end(1006)
        await until(lambda: len(discord.sockets) == 3 and discord.served(vc), 5)
        await vc.disconnect()
        assert discord.registered is None and discord.place is None
        assert discord.served(await discord.a.connect(timeout=0.5))
