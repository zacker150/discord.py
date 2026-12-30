"""Reproduces the bugs of ../README.md against the real library code.

usage: python specs/socket-reader/repro/repro.py [case ...]     (all cases by default)

DISCORD_SRC=<checkout> tests that checkout instead of this one.
Only Discord is fake: a UDP socket on 127.0.0.1, or a gateway that is down. Where a bug needs one thread to
be overtaken by another, `Hold` stops that thread in front of one line of the library, as the OS could.
Every case prints what happened, and the last line of each says whether the bug is there. The exit status is
the number of cases that reproduced.
"""

import asyncio
import contextlib
import logging
import os
import select
import socket
import sys
import threading
import time
import types
from unittest.mock import Mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.environ.get('DISCORD_SRC') or os.path.join(HERE, '..', '..', '..'))

from discord.gateway import DiscordVoiceWebSocket  # noqa: E402
from discord.voice_state import SocketReader, VoiceConnectionState  # noqa: E402

logging.disable(logging.CRITICAL)
CASES = {}


def case(func):
    CASES[func.__name__] = func
    return func


class Hold:
    """Stops one thread the first time it is about to run a line of a SocketReader method."""

    def __init__(self, method, text=''):
        self.code, self.text = getattr(SocketReader, method).__code__, text
        self.reached, self.release = threading.Event(), threading.Event()
        with open(self.code.co_filename, encoding='utf-8') as f:
            self.source = f.readlines()

    def trace(self, frame, event, arg):
        if frame.f_code is not self.code:
            return None
        if event == 'line' and not self.reached.is_set() and self.text in self.source[frame.f_lineno - 1]:
            self.reached.set()
            self.release.wait(20)
        return self.trace

    def __enter__(self):  # Applies to threads started from now on, and to this one.
        threading.settrace(self.trace)
        return self

    def __exit__(self, *_):
        threading.settrace(None)
        self.release.set()

    def release_soon(self):
        """Time for the others to overtake it, unless a lock keeps them waiting for it."""
        threading.Timer(0.5, self.release.set).start()

    def wait(self):
        assert self.reached.wait(5), 'the thread never got there'


def make_state(*, gateway_hangs=False):
    async def change_voice_state(*, channel, **_):
        if not gateway_hangs:
            raise ConnectionResetError('the gateway is down')
        if channel is not None:
            await asyncio.Event().wait()  # Sending the join takes forever.

    guild = types.SimpleNamespace(id=1, me=None, voice_client=None, change_voice_state=change_voice_state)
    channel = types.SimpleNamespace(id=10, guild=guild)
    return VoiceConnectionState(Mock(loop=asyncio.get_running_loop(), channel=channel, guild=guild))


@contextlib.contextmanager
def voice_server():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as server:
        server.bind(('127.0.0.1', 0))
        server.settimeout(5)
        yield server


def open_socket(state, server):
    state._create_socket()
    state.socket.connect(server.getsockname())
    state.socket.send(b'hello')
    return server.recvfrom(2048)[1]


def answer(ssrc, port):
    packet = bytearray(74)
    packet[1], packet[3] = 2, 70
    packet[4:8] = ssrc.to_bytes(4, 'big')
    packet[8:17] = b'127.0.0.1'
    packet[-2:] = port.to_bytes(2, 'big')
    return bytes(packet)


async def discover(state, ssrc, timeout):
    state.ssrc = ssrc
    ws = types.SimpleNamespace(_connection=state, loop=asyncio.get_running_loop())
    return await asyncio.wait_for(DiscordVoiceWebSocket.discover_ip(ws), timeout)


async def in_thread(func, *args):
    return await asyncio.get_running_loop().run_in_executor(None, func, *args)


def ended(state):
    state._socket_reader.join(1.5)
    return not state._socket_reader.is_alive()


async def settle():
    await asyncio.sleep(0.4)


@case
async def startup_forgets_stop():
    """StartupReset: a connect that fails at once stops the thread before run() has started."""
    with Hold('run') as run:
        state = make_state()
        await in_thread(run.wait)
        with contextlib.suppress(ConnectionResetError):
            await state.connect(reconnect=True, timeout=5, self_deaf=False, self_mute=False, resume=False)
        print('  connect() failed and disconnected; the reader was told to stop')
        run.release.set()
        alive = not ended(state)
    print(f'  1.5 s later the thread is alive: {alive}')
    leaked = 0
    for _ in range(300):  # The same without holding anything back: does it happen by itself?
        reader = SocketReader(state)
        reader.start()
        reader.stop()
        reader.join(0.02)
        leaked += reader.is_alive()
    print(f'  start() directly followed by stop(), nothing held: {leaked} of 300 threads never ended')
    state._socket_reader.stop()
    return alive


@case
async def startup_forgets_resume():
    """StartupReset: run() pauses a reader that a new socket had already set going."""
    with voice_server() as server:
        with Hold('run') as run:
            state = make_state()
            await in_thread(run.wait)
            open_socket(state, server)
            run.release.set()
            await settle()
        finding = asyncio.ensure_future(discover(state, 7, 3))
        requests = 0
        while not finding.done():
            with contextlib.suppress(socket.timeout):
                server.settimeout(0.2)
                _, client = await in_thread(server.recvfrom, 2048)
                server.sendto(answer(7, client[1]), client)
                requests += 1
        print(f'  the server answered {requests} requests; discover_ip: {finding.exception()!r}')
        state._socket_reader.stop()
        return isinstance(finding.exception(), asyncio.TimeoutError)


@case
async def lost_listener():
    """NoLock: a listener that joins while the last one leaves never gets a packet."""
    with voice_server() as server:
        state = make_state()
        await settle()
        client = open_socket(state, server)
        got = []
        first = Mock()
        state.add_socket_listener(first)
        with Hold('unregister', 'self._idle_paused = True') as leaving:
            thread = threading.Thread(target=state.remove_socket_listener, args=(first,))
            thread.start()
            leaving.wait()
            leaving.release_soon()
            state.add_socket_listener(got.append)
            thread.join()
        await settle()  # Lets a select that had already started time out.
        for _ in range(5):
            server.sendto(b'audio', client)
        await settle()
        reader = state._socket_reader
        print(f'  listeners: {len(reader._callbacks)}, running: {reader._running.is_set()}, packets: {len(got)} of 5')
        reader.stop()
        return not got


@contextlib.contextmanager
def count_selects():
    calls = [0]

    def counting(real):
        def call(*args):
            calls[0] += 1
            return real(*args)

        return call

    with contextlib.ExitStack() as stack:
        for name in ('select', 'poll'):
            if hasattr(select, name):
                stack.callback(setattr, select, name, getattr(select, name))
                setattr(select, name, counting(getattr(select, name)))
        yield calls


@case
async def spin_on_closed_socket():
    """NoLock: a listener that joins during soft_disconnect starts the reader on a closed socket."""
    with voice_server() as server:
        state = make_state()
        await settle()
        open_socket(state, server)  # No listener, so the reader is idle.
        with Hold('register', 'self._idle_paused = False') as joining:
            thread = threading.Thread(target=state.add_socket_listener, args=(Mock(),))
            thread.start()
            joining.wait()
            joining.release_soon()
            await state.soft_disconnect()
            thread.join()
        with count_selects() as calls:
            before = time.process_time()
            await asyncio.sleep(1)
            cpu = time.process_time() - before
        print(f'  1 s after soft_disconnect: {calls[0]} select calls, {cpu:.2f} s of CPU time')
        state._socket_reader.stop()
        return calls[0] > 100


async def stop_with_reader_held(stop, **options):
    """The reader has just seen that it needn't end. Then `stop` runs."""
    with Hold('_do_run', 'if not self._running.is_set():') as checking:
        state = make_state(**options)
        await in_thread(checking.wait)
        await stop(state)
        checking.release.set()
        done = ended(state)
        state._socket_reader.stop()
        return done


@case
async def stop_undone_by_unregister():
    """StopUndone: removing the last listener after disconnect() cancels the wakeup of stop()."""
    listener = Mock()

    async def stop(state):
        state.add_socket_listener(listener)
        await state.disconnect()
        state.remove_socket_listener(listener)

    done = await stop_with_reader_held(stop)
    print(f'  disconnect(), then remove_socket_listener(): the thread ended: {done}')
    return not done


@case
async def stop_undone_by_soft_disconnect():
    """StopUndone: a cancelled connect() pauses the reader that disconnect() stopped."""

    async def stop(state):
        joining = asyncio.ensure_future(
            state.connect(reconnect=True, timeout=30, self_deaf=False, self_mute=False, resume=False)
        )
        await asyncio.sleep(0.1)
        await state.disconnect()
        joining.cancel()
        await asyncio.wait([joining])

    done = await stop_with_reader_held(stop, gateway_hangs=True)
    print(f'  disconnect() during connect(), which is then cancelled: the thread ended: {done}')
    return not done


@case
async def stop_undone_without_lock():
    """NoLock: remove_socket_listener() is halfway when disconnect() stops the reader."""
    listener = Mock()

    async def stop(state):
        state.add_socket_listener(listener)
        state._socket_reader.resume()
        leaving = Hold('unregister', 'self._running.clear()')
        thread = threading.Thread(target=run_traced, args=(leaving, state.remove_socket_listener, listener))
        thread.start()
        leaving.wait()
        leaving.release_soon()
        await state.disconnect()
        thread.join()

    done = await stop_with_reader_held(stop)
    print(f'  disconnect() inside remove_socket_listener(): the thread ended: {done}')
    return not done


def run_traced(hold, func, *args):
    sys.settrace(hold.trace)
    try:
        func(*args)
    finally:
        sys.settrace(None)


@case
async def skipped_listener():
    """SkippedListener: a listener that removes itself makes the next one miss the packet."""
    with voice_server() as server:
        state = make_state()
        await settle()
        client = open_socket(state, server)
        got = []

        def once(data):
            state.remove_socket_listener(once)

        state.add_socket_listener(once)
        state.add_socket_listener(got.append)
        for i in range(3):
            server.sendto(b'audio %d' % i, client)
        await settle()
        print(f'  sent 3 packets; the listener that stayed got {got}')
        state._socket_reader.stop()
        return len(got) == 2


@case
async def high_descriptor():
    """SelectLimit: select() can't watch a descriptor of 1024 or more (not on Windows)."""
    if sys.platform == 'win32':
        print('  skipped: on Windows select() has no such limit')
        return None
    import resource

    hard = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
    if hard != resource.RLIM_INFINITY and hard < 1200:
        print(f'  skipped: this process may open only {hard} files')
        return None
    resource.setrlimit(resource.RLIMIT_NOFILE, (4096 if hard == resource.RLIM_INFINITY else min(hard, 4096), hard))
    with voice_server() as server:
        state = make_state()
        await settle()
        others = []
        try:
            for _ in range(1100):
                others.append(os.open(os.devnull, os.O_RDONLY))
            client = open_socket(state, server)
            got = []
            state.add_socket_listener(got.append)
            server.sendto(b'audio', client)
            with count_selects() as calls:
                before = time.process_time()
                await asyncio.sleep(1)
                cpu = time.process_time() - before
        finally:
            for fd in others:
                os.close(fd)
        print(
            f'  descriptor {state.socket.fileno()}: {len(got)} of 1 packets, {calls[0]} selects and {cpu:.2f} s CPU in 1 s'
        )
        state._socket_reader.stop()
        return not got and calls[0] > 100


@case
async def stale_answer():
    """StaleAnswer: after a move, a second answer from the old voice server is taken for the new one's."""
    with voice_server() as old, voice_server() as new:
        state = make_state()
        await settle()
        state._create_socket()
        state.socket.connect(old.getsockname())
        finding = asyncio.ensure_future(discover(state, 7, 5))
        _, client = await in_thread(old.recvfrom, 2048)
        await in_thread(old.recvfrom, 2048)  # The first answer is slow, so discover_ip asks again.
        old.sendto(answer(7, 1111), client)
        first = await finding
        await settle()
        old.sendto(answer(7, 1111), client)  # The answer to the second request.
        await settle()
        # _follow_to_new_server: the same socket is connected to the new server.
        state.socket.connect(new.getsockname())
        finding = asyncio.ensure_future(discover(state, 8, 5))
        _, client = await in_thread(new.recvfrom, 2048)
        await asyncio.sleep(0.1)
        early = finding.done()
        new.sendto(answer(8, 2222), client)
        second = await finding
        print(f'  old server: {first}; new server answers port 2222, discover_ip returned {second}')
        print(f'  it returned before the new server had answered: {early}')
        state._socket_reader.stop()
        return second[1] == 1111


async def main(names):
    results = {}
    for name in names:
        print(f'{name}: {CASES[name].__doc__}', flush=True)
        results[name] = await CASES[name]()
        print('  ->', {True: 'REPRODUCED', False: 'not reproduced', None: 'skipped'}[results[name]], flush=True)
    return results


if __name__ == '__main__':
    found = asyncio.run(main(sys.argv[1:] or list(CASES)))
    sys.stdout.flush()
    os._exit(sum(result is True for result in found.values()))  # The number still there. Leaked threads mustn't matter.
