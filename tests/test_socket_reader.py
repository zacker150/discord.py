"""The thread that reads voice packets, `SocketReader`, with real UDP sockets on 127.0.0.1.

The name after each test is the bug in specs/socket-reader that it covers.
"""

import gc
import os
import select
import socket
import sys
import threading
import time
import types
import weakref

import pytest

from discord import voice_state
from discord.voice_state import SocketReader


def wait_for(condition, timeout=3.0):
    end = time.monotonic() + timeout
    while not condition() and time.monotonic() < end:
        time.sleep(0.005)
    return condition()


def limit_select(monkeypatch):
    """Makes the reader see a socket whose descriptor is 1024 or higher, as on Linux: select() refuses it, poll() doesn't."""

    def limited(*_):
        raise ValueError('filedescriptor out of range in select()')

    class Poll:
        def register(self, sock, events):
            assert events == 1
            self.sock = sock

        def poll(self, milliseconds):
            return select.select([self.sock], [], [], milliseconds / 1000)[0]

    monkeypatch.setattr(voice_state, 'select', types.SimpleNamespace(select=limited, poll=Poll, POLLIN=1))
    monkeypatch.setattr(voice_state, 'sys', types.SimpleNamespace(platform='linux'), raising=False)


@pytest.fixture
def server():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(('127.0.0.1', 0))
        sock.settimeout(5)
        yield sock


def connect(server):
    """The bot's socket, connected to the server."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setblocking(False)
    sock.connect(server.getsockname())
    return sock


@pytest.fixture
def client(server):
    with connect(server) as sock:
        yield sock


@pytest.fixture
def make_reader():
    """Makes readers that are not started, and ends them after the test."""
    readers = []

    def make(sock=None, **kwargs):
        readers.append(SocketReader(types.SimpleNamespace(socket=sock), **kwargs))
        return readers[-1]

    yield make
    for reader in readers:
        reader.stop()
        if reader.is_alive():
            reader.join(2)


@pytest.fixture
def start_reader(make_reader):
    """Starts a reader of this socket with these listeners."""

    def start(sock, *listeners):
        reader = make_reader(sock, start_paused=False)
        for listener in listeners:
            reader.register(listener)
        reader.start()
        return reader

    return start


def test_a_socket_that_select_cannot_watch(monkeypatch, server, client, start_reader):  # SelectLimit
    limit_select(monkeypatch)
    got = []
    start_reader(client, got.append)
    server.sendto(b'audio', client.getsockname())
    assert wait_for(lambda: got) == [b'audio']


@pytest.mark.skipif(sys.platform == 'win32', reason='select() has no such limit on Windows')
def test_a_descriptor_over_1024(server, start_reader):  # SelectLimit
    import resource

    before = resource.getrlimit(resource.RLIMIT_NOFILE)
    others = []
    try:
        if before[0] != resource.RLIM_INFINITY and before[0] < 2048:
            try:
                resource.setrlimit(resource.RLIMIT_NOFILE, (2048, before[1]))
            except (ValueError, OSError):
                pytest.skip('this process may not open enough files')
        while not others or others[-1] < 1024:
            others.append(os.open(os.devnull, os.O_RDONLY))
        with connect(server) as client:
            assert client.fileno() >= 1024
            got = []
            reader = start_reader(client, got.append)
            server.sendto(b'audio', client.getsockname())
            assert wait_for(lambda: got) == [b'audio']
            reader.stop()
            reader.join(2)
    finally:
        for descriptor in others:
            os.close(descriptor)
        resource.setrlimit(resource.RLIMIT_NOFILE, before)


def test_a_platform_without_poll_uses_select(monkeypatch, server, client, start_reader):
    monkeypatch.setattr(voice_state, 'select', types.SimpleNamespace(select=select.select))
    monkeypatch.setattr(voice_state, 'sys', types.SimpleNamespace(platform='linux'), raising=False)
    got = []
    start_reader(client, got.append)
    server.sendto(b'audio', client.getsockname())
    assert wait_for(lambda: got) == [b'audio']


def missing(server):
    return voice_state.MISSING


def closed(server):
    sock = connect(server)
    sock.close()
    return sock


def unconnected(server):
    return socket.socket(socket.AF_INET, socket.SOCK_DGRAM)


def with_packet(server):
    sock = connect(server)
    server.sendto(b'x', sock.getsockname())
    time.sleep(0.05)
    return sock


def unreachable(server):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as gone:
        gone.bind(('127.0.0.1', 0))
        sock = connect(gone)
    sock.send(b'x')
    time.sleep(0.05)
    return sock


@pytest.mark.parametrize('make', [missing, closed, unconnected, connect, with_packet, unreachable])
def test_waiting_gives_what_select_gives(server, make):
    """The same result, or the same kind of error, whatever state the socket is in."""

    def result(wait):
        sock = make(server)
        try:
            return bool(wait(sock))
        except Exception as e:
            return type(e)
        finally:
            if sock:
                sock.close()

    expected = result(lambda sock: select.select([sock], [], [], 0.05)[0])
    assert result(lambda sock: voice_state._wait_readable(sock, 0.05)) == expected


class HeldEvent(threading.Event):
    """An event that holds up the first thread that calls `held` on it, as the OS could."""

    def __init__(self, held, value):
        super().__init__()
        self.held = held
        self.reached = threading.Event()
        self.release = threading.Event()
        if value:
            super().set()

    def _hold(self, name):
        if name == self.held and not self.reached.is_set():
            self.reached.set()
            self.release.wait(5)

    def is_set(self):
        self._hold('is_set')
        return super().is_set()

    def set(self):
        self._hold('set')
        super().set()

    def clear(self):
        self._hold('clear')
        super().clear()


def overtake(reader, held, first, second):
    """One thread runs `first` up to where it calls `held` on `_running`. Meanwhile another one runs `second`."""
    event = reader._running = HeldEvent(held, reader._running.is_set())
    threads = [threading.Thread(target=call) for call in (first, second)]
    threads[0].start()
    assert event.reached.wait(5)
    threads[1].start()
    threads[1].join(0.2)  # It can't end while `first` keeps it waiting.
    event.release.set()
    for thread in threads:
        thread.join(5)
        assert not thread.is_alive()


def listener(_):
    pass


def other_listener(_):
    pass


def test_a_listener_that_joins_while_the_last_one_leaves_is_served(make_reader):  # NoLock
    reader = make_reader()
    reader.register(listener)
    reader.resume()
    overtake(reader, 'clear', lambda: reader.unregister(listener), lambda: reader.register(other_listener))
    assert reader._running.is_set()


def test_a_listener_that_joins_during_a_disconnect_does_not_wake_the_reader(make_reader):  # NoLock
    reader = make_reader()
    reader.resume()
    overtake(reader, 'set', lambda: reader.register(listener), reader.pause)
    assert not reader._running.is_set()  # It would ask for the closed socket again and again.


def test_a_listener_that_leaves_during_a_disconnect_does_not_undo_the_stop(make_reader):  # NoLock
    reader = make_reader()
    reader.register(listener)
    reader.resume()
    overtake(reader, 'clear', lambda: reader.unregister(listener), reader.stop)
    assert reader._running.is_set()


def test_a_reader_whose_last_listener_leaves_while_it_resumes_sleeps(make_reader):  # NoLock
    reader = make_reader()
    reader.pause()
    reader.register(listener)
    overtake(reader, 'set', reader.resume, lambda: reader.unregister(listener))
    assert not reader._running.is_set()


@pytest.mark.parametrize('method', ['register', 'unregister', 'pause', 'resume', 'stop'])
def test_a_listener_can_call_the_reader_and_holds_up_nobody(server, client, start_reader, method):
    inside, go, done = threading.Event(), threading.Event(), threading.Event()
    arguments = [other_listener] if 'register' in method else []

    def blocked(_):
        inside.set()
        go.wait(5)
        getattr(reader, method)(*arguments)
        done.set()

    reader = start_reader(client)
    reader.register(blocked)
    server.sendto(b'audio', client.getsockname())
    assert inside.wait(5)
    others = threading.Thread(target=lambda: getattr(reader, method)(*arguments))
    others.start()
    others.join(2)
    assert not others.is_alive()
    go.set()
    assert done.wait(5)


def test_a_listener_that_leaves_does_not_hide_the_packet_from_the_next(server, client, start_reader):  # SkippedListener
    got = []

    def once(_):
        reader.unregister(once)

    reader = start_reader(client, once, got.append)
    server.sendto(b'first', client.getsockname())
    server.sendto(b'second', client.getsockname())
    assert wait_for(lambda: b'second' in got)
    assert got == [b'first', b'second']


@pytest.mark.parametrize('on_another_thread', [False, True])
def test_a_listener_is_not_called_after_it_was_removed(server, client, start_reader, on_another_thread):
    calls = []

    def remove_the_next(data):
        if on_another_thread:
            thread = threading.Thread(target=reader.unregister, args=(removed,))
            thread.start()
            thread.join(5)
        else:
            reader.unregister(removed)
        calls.append(data)

    def removed(_):
        calls.append('called after its removal')

    reader = start_reader(client, remove_the_next, removed)
    server.sendto(b'first', client.getsockname())
    server.sendto(b'second', client.getsockname())
    assert wait_for(lambda: b'second' in calls)
    assert calls == [b'first', b'second']


def test_a_listener_added_during_a_packet_gets_the_next_one(server, client, start_reader):
    got = []

    def adds(data):
        if data == b'first':
            reader.register(got.append)

    reader = start_reader(client, adds)
    server.sendto(b'first', client.getsockname())
    server.sendto(b'second', client.getsockname())
    assert wait_for(lambda: got) == [b'second']


def test_a_removed_listener_is_freed(server, client, start_reader):
    class Listener:
        called = False

        def __call__(self, _):
            Listener.called = True

    listener = Listener()
    reader = start_reader(client, listener)
    server.sendto(b'audio', client.getsockname())
    assert wait_for(lambda: Listener.called)
    reader.unregister(listener)
    gone = weakref.ref(listener)
    del listener
    assert wait_for(lambda: gc.collect() is not None and gone() is None)


def test_a_packet_of_the_previous_server_is_dropped(server, client, start_reader):  # StaleAnswer
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as new:
        new.bind(('127.0.0.1', 0))
        server.sendto(b'old', client.getsockname())
        assert select.select([client], [], [], 5)[0]
        client.connect(new.getsockname())
        got = []
        start_reader(client, got.append)
        new.sendto(b'new', client.getsockname())
        assert wait_for(lambda: b'new' in got)
        assert got == [b'new']


@pytest.mark.parametrize(
    ('sender', 'arrives'),
    [
        (('fe80::1', 5000, 0, 9), True),  # recvfrom() doesn't tell the flow label.
        (('fe80::1', 5001, 0x12345, 9), False),
        (('fe80::2', 5000, 0x12345, 9), False),
    ],
)
def test_only_host_and_port_tell_servers_apart(make_reader, sender, arrives):
    reader = make_reader(types.SimpleNamespace(getpeername=lambda: ('fe80::1', 5000, 0x12345, 9)))
    got = []
    reader.register(got.append)
    reader._deliver(b'audio', sender)
    assert bool(got) == arrives


def test_a_stop_before_the_thread_runs_ends_it(make_reader):  # StartupReset
    reader = make_reader()
    reader.stop()
    reader.start()
    reader.join(2)
    assert not reader.is_alive()


def test_a_resume_before_the_thread_runs_is_kept(server, client, make_reader):  # StartupReset
    got = []
    reader = make_reader(client)
    reader.register(got.append)
    reader.resume()
    reader.start()
    server.sendto(b'audio', client.getsockname())
    assert wait_for(lambda: got) == [b'audio']


@pytest.mark.parametrize('late', ['pause', 'unregister'])
def test_nothing_takes_back_a_stop(make_reader, late):  # StopUndone
    reader = make_reader()
    reader.register(listener)
    reader.resume()
    checking = reader._running = HeldEvent('is_set', True)
    reader.start()
    assert checking.reached.wait(5)  # It has just seen that it needn't end.
    reader.stop()
    if late == 'pause':
        reader.pause()
    else:
        reader.unregister(listener)
    checking.release.set()
    reader.join(2)
    assert not reader.is_alive()


@pytest.fixture
def fast_switches():
    """Python switches threads every microsecond instead of every 5 milliseconds."""
    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    yield
    sys.setswitchinterval(interval)


def test_everything_works_after_threads_came_and_went(server, make_reader, fast_switches):
    """Listeners come and go on three threads while the socket is closed and replaced: 4 rounds, and at least 2 seconds."""
    rounds, end = 0, time.monotonic() + 2
    while rounds < 4 or time.monotonic() < end:
        reader = make_reader()
        reader.start()
        busy = threading.Event()

        def come_and_go():
            while not busy.is_set():
                listener = lambda _: None  # noqa: E731
                reader.register(listener)
                reader.unregister(listener)

        threads = [threading.Thread(target=come_and_go) for _ in range(3)]
        try:
            for thread in threads:
                thread.start()
            for _ in range(3):
                if reader.state.socket:
                    reader.pause()
                    reader.state.socket.close()
                time.sleep(0.002)
                reader.state.socket = connect(server)
                reader.resume()
            if rounds % 2:  # They still come and go when it is stopped.
                reader.stop()
                reader.join(3)
                assert not reader.is_alive()
            busy.set()
            for thread in threads:
                thread.join(5)
            if not rounds % 2:
                got = []
                reader.register(got.append)
                server.sendto(b'audio', reader.state.socket.getsockname())
                assert wait_for(lambda: got) == [b'audio']
                reader.stop()
                reader.join(3)
                assert not reader.is_alive()
        finally:  # A failed round must not leave threads behind.
            busy.set()
            if reader.state.socket:
                reader.state.socket.close()
        rounds += 1
