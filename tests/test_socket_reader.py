"""The thread that reads voice packets, `SocketReader`, with real UDP sockets on 127.0.0.1.

The name after each test is the bug in specs/socket-reader that it covers.
"""

import os
import select
import socket
import sys
import time
import types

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
