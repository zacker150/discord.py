"""Walk paths from Init and check every observable step against the TLC graph."""

from collections import deque
import contextlib
import json
from pathlib import Path
import select
import socket

from fakes.clock import FakeClockLoop, Hang, UnsafeJump


class Ready(deque):
    """Record even callbacks that leave no output and disappear within one turn."""

    ran: list

    def popleft(self):
        handle = super().popleft()
        self.ran.append(handle)
        return handle


class Waiting(Exception):
    """The promised thread has not posted yet."""


def replay(path, rows, reader, writer):
    loop = FakeClockLoop()
    queue = loop._ready = Ready()
    timers = {}
    ready = None
    seen = []
    emit = seen.append
    errors = []
    real_wait = loop._wake.wait

    def wait(timeout=None):
        if timeout is None:
            assert not real_wait(0)
            raise Waiting
        return real_wait(timeout)

    def receive():
        assert reader.recv(1) == b'x'
        loop.remove_reader(reader)
        emit('io')

    loop._wake.wait = wait
    with contextlib.ExitStack() as stack:
        stack.callback(loop.close)
        promise = contextlib.ExitStack()
        stack.enter_context(promise)
        for action, target in path:
            now, first, second, source, output, failed = rows[target][0]
            seen.clear()
            queue.ran = []
            expected = []
            if action in ('setfirst', 'setsecond'):
                when = 1 if action == 'setfirst' else 2
                timers[when] = loop.call_at(when, emit, 'one' if when == 1 else 'two')
            elif action in ('cancelfirst', 'cancelsecond'):
                when = 1 if action == 'cancelfirst' else 2
                handle = timers.pop(when, None)
                if handle is not None:
                    handle.cancel()
                    assert handle.cancelled()
                emit('cancelled' + str(when))
            elif action == 'wait':
                promise.enter_context(loop.external())
            elif action == 'release':
                if loop._external:
                    promise.close()
                else:
                    assert loop.remove_reader(reader)
            elif action == 'thread':
                ready = loop.call_soon_threadsafe(emit, action)
                promise.close()
            elif action == 'soon':
                ready = loop.call_soon(emit, action)
            elif action in ('socket', 'io'):
                loop.add_reader(reader, receive)
                if action == 'io':
                    writer.sendall(b'x')
                    select.select([reader], [], [])
            elif action == 'error':
                error = {'message': 'error'}
                errors.append(error)
                loop.call_exception_handler(error)
            elif action == 'poll':
                if output in ('one', 'two'):
                    expected.append(timers.pop(1 if output == 'one' else 2))
                elif output in ('soon', 'thread'):
                    expected.append(ready)
                    ready = None
                elif output == 'io':
                    expected.append(loop._selector.get_key(reader).data[0])
                try:
                    loop._run_once()
                except Waiting:
                    emit('wait')
                except UnsafeJump:
                    emit('socket')
                except Hang:
                    emit('hang')
            elif action == 'close':
                try:
                    # Close models terminal queue disposal, after scenario shutdown.
                    loop.close()
                    loop.check_errors()
                except AssertionError as exc:
                    assert errors and exc.args == (errors,)
                    emit('fail')
                else:
                    emit('clean')
                promise.close()
                errors.clear()
                timers.clear()
                ready = None
            else:
                assert action == 'done' and loop.is_closed()
                continue

            assert seen == ([] if output == 'none' else [output]), path
            assert list(map(id, queue.ran)) == list(map(id, expected)), path
            assert loop.time() == now and loop.errors == errors and bool(errors) == failed
            assert loop.is_closed() == (action == 'close')
            assert loop._external == int(source == 'wait')
            assert set(timers) == {n for n, live in [(1, first), (2, second)] if live}
            pending = [h for h in loop._scheduled if not h.cancelled()]
            assert sorted(map(id, pending)) == sorted(map(id, timers.values())), path
            for n, handle in timers.items():
                assert handle.when() == n and handle._callback is emit
                assert handle._args == ('one' if n == 1 else 'two',)
            assert len(loop._ready) == int(source in ('soon', 'thread'))
            if loop._ready:
                active = loop._ready[0]
                assert active is ready and active._callback is emit and active._args == (source,)
            if not loop.is_closed():
                assert len(loop._selector.get_map()) == int(source in ('io', 'socket'))
                if loop._sockets():
                    handle, write = loop._selector.get_key(reader).data
                    assert handle._callback is receive and not handle._args and write is None
                    assert bool(select.select([reader], [], [], 0)[0]) == (source == 'io')
        if select.select([reader], [], [], 0)[0]:
            assert reader.recv(1) == b'x'


def test_all_clock_edges():
    graph = Path(__file__).resolve().parents[1] / 'specs/fakes-core/clock.graph'
    rows = [json.loads(line) for line in graph.read_text().splitlines()]
    initial = next(i for i, (state, _) in enumerate(rows) if state == [0, 0, 0, 'idle', 'none', False])
    paths = {initial: []}
    todo = deque([initial])
    count = 0
    reader, writer = socket.socketpair()
    with reader, writer:
        while todo:
            index = todo.popleft()
            for action, target in rows[index][1].items():
                path = paths[index] + [(action, target)]
                if target not in paths:
                    paths[target] = path
                    todo.append(target)
                replay(path, rows, reader, writer)
                count += 1
        # Keep both live handles through two deliveries and an idle turn.
        path = []
        index = initial
        for action in ('setsecond', 'setfirst', 'poll', 'poll', 'poll', 'close'):
            index = rows[index][1][action]
            path.append((action, index))
        replay(path, rows, reader, writer)
    assert len(paths) == len(rows) == 280 and count == 2158
