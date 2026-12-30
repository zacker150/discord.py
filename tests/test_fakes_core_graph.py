"""Replay the complete bounded input alphabet against actual selector loops."""

import json
from pathlib import Path
import select
import socket

from fakes.clock import FakeClockLoop, Hang, UnsafeJump


def inputs(state):
    now, first, second, source, _, _ = state
    yield from ('error', 'close', 'cancelfirst', 'cancelsecond', 'poll')
    if now < 1 and not first:
        yield 'setfirst'
    if now < 2 and not second:
        yield 'setsecond'
    if source == 'idle':
        yield from ('io', 'thread', 'wait', 'soon', 'socket')
    if source in ('wait', 'socket'):
        yield 'release'
    if source == 'wait':
        yield 'thread'


class Waiting(Exception):
    """Observe a blocking select without actually sleeping."""


def transition(state, action, reader, writer):
    now, first, second, source, _, failed = state
    loop = FakeClockLoop(now)
    outputs = []

    def receive():
        reader.recv(1)
        loop.remove_reader(reader)
        outputs.append('io')

    def arrive(kind):
        if kind == 'soon':
            loop.call_soon(outputs.append, kind)
        elif kind == 'thread':
            loop.call_soon_threadsafe(outputs.append, kind)
        elif kind in ('socket', 'io'):
            loop.add_reader(reader, receive)
            if kind == 'io':
                writer.sendall(b'x')
                select.select([reader], [], [])
        elif kind == 'wait':
            wait.__enter__()

    def select_now(timeout):
        if timeout is None:
            raise Waiting
        return original(timeout)

    original = loop._select
    loop._select = select_now
    wait = loop.external()
    try:
        arrive(source)
        if failed or action == 'error':
            loop.call_exception_handler({'message': 'error'})
        for when, active, name, output in ((1, first, 'first', 'one'), (2, second, 'second', 'two')):
            if active or action in ('set' + name, 'cancel' + name):
                handle = loop.call_at(when, outputs.append, output)
                if action == 'cancel' + name:
                    handle.cancel()
        if action == 'poll':
            try:
                loop._run_once()
            except Waiting:
                outputs.append('wait')
            except UnsafeJump:
                outputs.append('socket')
            except Hang:
                outputs.append('hang')
        elif action == 'close':
            loop.close()
            try:
                loop.check_errors()
            except AssertionError:
                outputs.append('fail')
            else:
                outputs.append('clean')
        else:
            if source == 'wait' and action in ('thread', 'release'):
                wait.__exit__(None, None, None)
            if action == 'release' and source == 'socket':
                loop.remove_reader(reader)
            arrive(action)

        pending = {t.when() for t in loop._scheduled if not t.cancelled()}
        if loop.is_closed():
            remaining = 'idle'
            assert not loop._ready
        elif loop._external:
            remaining = 'wait'
        elif loop._sockets():
            remaining = 'io' if select.select([reader], [], [], 0)[0] else 'socket'
        elif loop._ready:
            remaining = loop._ready[0]._args[0]
        else:
            remaining = 'idle'
        assert len(outputs) <= 1
        return [
            loop.time(),
            int(1 in pending),
            int(2 in pending),
            remaining,
            outputs[0] if outputs else 'none',
            bool(loop.errors),
        ]
    finally:
        if loop._external:
            wait.__exit__(None, None, None)
        loop.close()
        if select.select([reader], [], [], 0)[0]:
            reader.recv(1)


def test_all_clock_edges():
    path = Path(__file__).resolve().parents[1] / 'specs/fakes-core/clock.graph'
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert len(rows) == 172 and sum(len(edges) for _, edges in rows) == 1438
    reader, writer = socket.socketpair()
    with reader, writer:
        for state, edges in rows:
            assert edges.keys() == set(inputs(state)), state
            for action, target in edges.items():
                assert transition(state, action, reader, writer) == rows[target][0], (state, action)
