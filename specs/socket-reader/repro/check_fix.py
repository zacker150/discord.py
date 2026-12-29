"""Tries to break ../proposed.patch. Run it with DISCORD_SRC=<a checkout that has the patch>.

usage: python specs/socket-reader/repro/check_fix.py [check ...]
"""

import asyncio
import gc
import os
import random
import select
import socket
import sys
import threading
import time
import weakref
from unittest.mock import Mock

import repro
from repro import answer, discover, ended, in_thread, make_state, open_socket, settle, voice_server

from discord import voice_state

CHECKS = {}


def check(func):
    CHECKS[func.__name__] = func
    return func


@check
async def listener_calls_the_reader():
    """A listener may call any reader method, on the reader's own thread."""
    for name in ('register', 'unregister', 'pause', 'resume', 'stop'):
        with voice_server() as server:
            state = make_state()
            client = open_socket(state, server)
            reader, calls, others = state._socket_reader, [], []

            def listener(data):
                calls.append(data)
                method = getattr(reader, name)
                method(Mock()) if name == 'register' else method(listener) if name == 'unregister' else method()

            state.add_socket_listener(listener)
            state.add_socket_listener(others.append)
            server.sendto(b'1', client)
            await settle()
            server.sendto(b'2', client)
            await settle()
            going = {'pause': 1, 'stop': 1}.get(name, 2)
            assert len(others) == going, (name, others)
            assert len(calls) == (1 if name == 'unregister' else going), (name, calls)
            assert reader.is_alive() == (name != 'stop'), name
            reader.stop()
            assert ended(state), name


@check
async def listener_raises():
    with voice_server() as server:
        state = make_state()
        client = open_socket(state, server)
        got = []
        state.add_socket_listener(Mock(side_effect=RuntimeError))
        state.add_socket_listener(got.append)
        for _ in range(3):
            server.sendto(b'x', client)
        await settle()
        assert len(got) == 3
        state._socket_reader.stop()
        assert ended(state)


@check
async def blocked_listener_blocks_nobody():
    """The event loop and other threads never wait for a listener."""
    with voice_server() as server:
        state = make_state()
        client = open_socket(state, server)
        inside, release = threading.Event(), threading.Event()

        def listener(_):
            inside.set()
            release.wait(10)

        state.add_socket_listener(listener)
        server.sendto(b'x', client)
        assert await in_thread(inside.wait, 5)
        start = time.perf_counter()
        other = Mock()
        state.add_socket_listener(other)
        state.remove_socket_listener(other)
        await in_thread(state.remove_socket_listener, listener)
        await state.soft_disconnect()
        state._create_socket()
        await state.disconnect()
        took = time.perf_counter() - start
        release.set()
        assert ended(state)
        print(f'  all calls together took {took * 1000:.1f} ms')
        assert took < 0.5


@check
async def nothing_is_kept_alive():
    """A removed listener is free while the reader sleeps, and so is a disconnected voice client."""

    class Listener:
        def __call__(self, _):
            pass

    with voice_server() as server:
        state = make_state()
        client = open_socket(state, server)
        listener = Listener()
        gone = weakref.ref(listener)
        state.add_socket_listener(listener)
        server.sendto(b'x', client)
        await settle()
        state.remove_socket_listener(listener)
        del listener
        await settle()
        gc.collect()
        assert gone() is None, 'the sleeping reader keeps a removed listener'
        await state.disconnect()
        assert ended(state)
        gone = weakref.ref(state)
        del state
        await asyncio.sleep(0)
        gc.collect()
        assert gone() is None, 'the voice state is still referenced'


def outcome(wait, sock, timeout=0.05):
    start = time.perf_counter()
    try:
        result = bool(wait(sock, timeout))
    except Exception as e:
        result = type(e).__name__
    return result, time.perf_counter() - start < timeout / 2  # Did it return at once?


@check
async def waits_like_select():
    """_wait_readable against the select() call of today, in every state the socket can be in."""

    def today(sock, timeout):
        return select.select([sock], [], [], timeout)[0]

    def new():
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setblocking(False)
        return sock

    def refused():
        with new() as dead:
            dead.bind(('127.0.0.1', 0))
            address = dead.getsockname()
        sock = new()
        sock.connect(address)
        sock.send(b'x')
        time.sleep(0.05)
        return sock

    def refused_then_read():
        sock = refused()
        try:
            sock.recv(1)
        except OSError:
            pass
        return sock

    def closed():
        sock = new()
        sock.close()
        return sock

    with voice_server() as server:

        def with_packet(count=1):
            sock = new()
            sock.connect(server.getsockname())
            sock.send(b'x')
            for _ in range(count):
                server.sendto(b'x', sock.getsockname())
            time.sleep(0.05)
            return sock

        states = {
            'missing': lambda: voice_state.MISSING,
            'closed': closed,
            'not connected': new,
            'connected, quiet': lambda: with_packet(0),
            'packet waiting': with_packet,
            'port unreachable': refused,
            'port unreachable, after recv': refused_then_read,
        }
        for name, make in states.items():
            before, after = outcome(today, make()), outcome(voice_state._wait_readable, make())
            print(f'  {name}: select {before}, patch {after}')
            assert before == after, name

        # Closed by another thread while waiting.
        took = []
        for wait in (today, voice_state._wait_readable):
            sock = with_packet(0)
            threading.Timer(0.1, sock.close).start()
            result, _ = outcome(wait, sock, 0.25)
            start = time.perf_counter()
            took.append((result, 'then', outcome(wait, sock)[0], round(time.perf_counter() - start, 1)))
        print(f'  closed while waiting: select {took[0]}, patch {took[1]}')
        assert took[0] == took[1]

        # A packet wakes it up.
        sock = with_packet(0)
        address = sock.getsockname()
        threading.Timer(0.1, server.sendto, (b'x', address)).start()
        start = time.perf_counter()
        assert voice_state._wait_readable(sock, 5)
        took = time.perf_counter() - start
        print(f'  a packet after 100 ms wakes it after {took * 1000:.0f} ms')
        assert took < 1


@check
async def a_move_never_breaks():
    """Whatever the new server puts into its answer, it is used, and only the old server's packets are dropped."""
    with voice_server() as old, voice_server() as new:
        state = make_state()
        client = open_socket(state, old)
        old.sendto(b'old audio', client)  # Nobody listens yet, so it stays in the socket.
        await settle()
        state.socket.connect(new.getsockname())
        got = []
        state.add_socket_listener(got.append)
        finding = asyncio.ensure_future(discover(state, 8, 5))
        _, client = await in_thread(new.recvfrom, 2048)
        new.sendto(answer(0, 2222), client)  # Not the SSRC that was asked for.
        assert await finding == ('127.0.0.1', 2222)
        new.sendto(b'new audio', client)
        await settle()
        assert got == [answer(0, 2222), b'new audio'], got
        # The same server again, as when only the session is new.
        state.socket.connect(new.getsockname())
        new.sendto(b'more audio', client)
        await settle()
        assert got[-1] == b'more audio'
        state._socket_reader.stop()
        assert ended(state)


@check
async def stress():
    """Threads add and remove listeners while the event loop replaces the socket. Then everything still works."""
    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    rounds, stopping = 0, time.monotonic() + 15
    try:
        with voice_server() as server:
            while time.monotonic() < stopping:
                state = make_state()
                open_socket(state, server)
                busy = threading.Event()

                def churn():
                    while not busy.is_set():
                        listener = Mock()
                        state.add_socket_listener(listener)
                        state.remove_socket_listener(listener)

                threads = [threading.Thread(target=churn) for _ in range(3)]
                for thread in threads:
                    thread.start()
                for _ in range(random.randrange(5)):
                    await state.soft_disconnect()
                    await asyncio.sleep(random.random() / 200)
                    client = open_socket(state, server)
                if rounds % 2:  # Listeners still come and go when it is stopped.
                    await state.disconnect()
                    assert ended(state), 'the thread never ended'
                    busy.set()
                    await in_thread(lambda: [thread.join() for thread in threads])
                else:
                    busy.set()
                    await in_thread(lambda: [thread.join() for thread in threads])
                    got = threading.Event()
                    state.add_socket_listener(lambda _: got.set())
                    client = state.socket.getsockname()
                    server.sendto(b'x', ('127.0.0.1', client[1]))
                    assert await in_thread(got.wait, 5), 'a listener was never served'
                    await state.disconnect()
                    assert ended(state), 'the thread never ended'
                rounds += 1
    finally:
        sys.setswitchinterval(interval)
    print(f'  {rounds} rounds')


async def main(names):
    failed = 0
    for name in names:
        print(name, flush=True)
        try:
            await CHECKS[name]()
        except AssertionError as e:
            failed += 1
            print('  FAILED', repr(e), flush=True)
        else:
            print('  ok', flush=True)
    return failed


if __name__ == '__main__':
    if not hasattr(voice_state, '_wait_readable'):
        sys.exit(f'{os.path.dirname(voice_state.__file__)} does not have the patch (repro.py is for that)')
    del repro
    failures = asyncio.run(main(sys.argv[1:] or list(CHECKS)))
    sys.stdout.flush()
    os._exit(failures)
