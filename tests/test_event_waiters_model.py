"""Takes every step of the model in specs/event-waiters in the library, and compares what can be seen after each.

waiters.graph has the states and steps that TLC found for two calls of Client.wait_for and two events, which can be inside
each other. graph.py made it. The event loop here runs one callback at a time, the one that the model's step is about.
"""

from __future__ import annotations

import asyncio
import collections
import contextvars
import functools
import importlib.util
import pathlib

import discord
from discord.client import _Waiter

SPEC = pathlib.Path(__file__).resolve().parents[1] / 'specs' / 'event-waiters'
_module = importlib.util.spec_from_file_location('event_waiters_graph', SPEC / 'graph.py')
assert _module and _module.loader
graph = importlib.util.module_from_spec(_module)
_module.loader.exec_module(graph)


class Loop(asyncio.AbstractEventLoop):
    """Runs nothing by itself."""

    def __init__(self):
        self.ready = []

    def call_soon(self, callback, *args, context=None):
        handle = asyncio.Handle(callback, args, self, context or contextvars.copy_context())
        self.ready.append(handle)
        return handle

    call_soon_threadsafe = call_soon

    def create_future(self):
        return asyncio.Future(loop=self)

    def create_task(self, coro, **kwargs):
        return asyncio.Task(coro, loop=self, **kwargs)

    def get_debug(self):
        return False

    def is_closed(self):
        return False

    def call_exception_handler(self, context):
        raise AssertionError(context)


class Client(discord.Client):
    def _schedule_event(self, coro, event_name, *args, **kwargs):
        self.handled.append(args[0])  # The handler itself is no part of the model

    async def on_ping(self, number): ...


class Abandon(BaseException):
    """Ends the checks that run when a walk is over. No check of an app raises this."""


class BadBool:
    def __bool__(self):
        raise ValueError


class Library:
    """One client with a `check` that gives control back to the walk."""

    def __init__(self, client, control):
        self.loop = Loop()
        self.client, self.control = client, control
        client.loop = self.loop
        client._listeners.clear()
        client.handled = []
        self.futures, self.tasks, self.outcomes = [None, None], [None, None], ['none', 'none']
        self.started = [None, None]
        self.numbers = {}
        self.stack = []
        self.events = 0

    # The steps of the model

    def register(self, w):
        before = set(self.client._listeners.get('ping', ()))
        coroutine = self.client.wait_for('ping', check=functools.partial(self.check, w))
        [self.futures[w]] = set(self.client._listeners['ping']) - before
        self.numbers[self.futures[w]] = w
        self.tasks[w] = self.loop.create_task(coroutine)
        self.started[w] = self.loop.ready[-1]

    def interrupt(self, w):
        self.tasks[w].cancel()

    def dispatch(self):
        self.events += 1
        number = self.events
        try:
            self.client.dispatch('ping', number)
        except Abandon:
            raise
        except BaseException as error:
            raise AssertionError('dispatch() raised') from error

    def check(self, w, number):
        self.stack.append([number, w])
        try:
            answer = self.control()
        finally:
            self.stack.pop()
        if answer == 'raise':
            raise ValueError
        if answer == 'cancelled':
            raise asyncio.CancelledError
        return BadBool() if answer == 'badbool' else answer == 'yes'

    def start(self, w):
        self.run(self.started[w])
        self.finish(w)

    def wake(self, w):
        self.run(self.find(w, lambda callback: getattr(callback, '__func__', None) != _Waiter.forget))
        self.finish(w)

    def forget(self, w):
        self.run(self.find(w, lambda callback: getattr(callback, '__func__', None) == _Waiter.forget))

    def collected(self, w):
        self.tasks[w] = self.started[w] = None
        [handle] = [h for h in self.loop.ready if h._callback == self.futures[w].cancel]
        self.run(handle)

    def find(self, w, matches):
        [handle] = [h for h in self.loop.ready if h._args == (self.futures[w],) and matches(h._callback)]
        return handle

    def run(self, handle):
        self.loop.ready.remove(handle)
        try:
            handle._context.run(handle._callback, *handle._args)
        finally:
            # The traceback of an error in a task keeps this frame. With the handle it would keep the coroutine, which is
            # about to be freed
            del handle

    def finish(self, w):
        task = self.tasks[w]
        if task.done():
            if task.cancelled():
                self.outcomes[w] = 'cancel'
            else:
                self.outcomes[w] = 'error' if task.exception() else 'event'
                assert task.exception() or task.result() == self.futures[w].result()

    def abandon(self):
        for future in self.futures:
            if future is not None and future.done() and not future.cancelled():
                future.exception()  # so that asyncio does not log that nobody asked for it
        for task in self.tasks:
            if task is not None:
                task._log_destroy_pending = False  # type: ignore
                if task.done() and not task.cancelled():
                    task.exception()

    # What can be seen of it, in the form of the graph

    def seen(self):
        waiters = []
        for w, future in enumerate(self.futures):
            if future is None:
                waiters.append(['none', 0, 'none', 'none'])
                continue
            got = 0
            if not future.done():
                state = 'pending'
            elif future.cancelled():
                state = 'cancelled'
            elif future.exception():
                state = 'error'
            else:
                state, got = 'result', future.result()
            task = self.tasks[w]
            if task is None or task.done():
                stage = 'done'
            else:
                stage = 'unstarted' if self.started[w] in self.loop.ready else 'waiting'
            waiters.append([state, got, stage, self.outcomes[w]])
        listed = [self.numbers[future] for future in self.client._listeners.get('ping', ())]
        return [waiters, listed, [[number, f'w{w + 1}'] for number, w in self.stack], sorted(self.client.handled)]


class Tour:
    """Walks from the first state until it has taken every step of each state that it can reach.

    Where the model leaves open what happens, which is only how a task ends that is cancelled after its event has come, the
    Python version decides.
    """

    def __init__(self, states):
        self.states = states
        self.reached = [[None] * len(steps) for _, steps in states]  # for each step, where it led to
        self.finished = [not steps for _, steps in states]
        self.taken = collections.Counter()
        self.walks = 0

    def run(self, client):
        while not self.finished[0]:
            self.walks += 1
            self.targets, self.path, self.step, self.error = [0], [], None, None
            library = self.library = Library(client, self.control)
            asyncio._set_running_loop(library.loop)
            try:
                self.control()
            except Abandon:
                pass
            finally:
                asyncio._set_running_loop(None)
                library.abandon()
            if self.error is not None:
                raise self.error
            # Every step leads on, never back
            for n in reversed(self.path):
                self.finished[n] = all(target is not None and self.finished[target] for target in self.reached[n])

    def control(self):
        """What a check does. An error must not reach the library, which would give it to whoever waits."""
        try:
            return self.take_steps()
        except Exception as error:
            self.error = error
            raise Abandon from error

    def take_steps(self):
        """Takes steps until one is the answer of a check, and returns that."""
        self.arrive()
        while True:
            at = self.path[-1]
            left = [n for n, target in enumerate(self.reached[at]) if target is None]
            left = left or [n for n, target in enumerate(self.reached[at]) if not self.finished[target]]
            if not left:
                raise Abandon
            self.step = left[0]
            action, by, self.targets = self.states[at][1][self.step]
            self.taken[action] += 1
            if action == 'Answer':
                return by  # dispatch() goes on, up to the next check or to its end
            getattr(self.library, action.lower())(*[int(by[1]) - 1] if by else [])  # by is w1, w2, or with the reason
            self.arrive()

    def arrive(self):
        seen = self.library.seen()
        found = [target for target in self.targets if self.states[target][0] == seen]
        if len(found) != 1:
            steps = [self.states[a][1][self.reached[a].index(b)][:2] for a, b in zip(self.path, self.path[1:])]
            last = self.path and self.states[self.path[-1]][1][self.step][:2]
            raise AssertionError(f'after {steps} and {last}: {seen}, not {[self.states[t][0] for t in self.targets]}')
        if self.path:
            self.reached[self.path[-1]][self.step] = found[0]
        self.path.append(found[0])


def test_graph_is_up_to_date():
    assert graph.load()[0]['sha256'] == graph.digest(), 'run specs/event-waiters/graph.py'


def test_every_step():
    tour = Tour(graph.load()[1])
    tour.run(Client(intents=discord.Intents.none()))
    assert set(tour.taken) == {action for _, steps in tour.states for action, _, _ in steps}
    visited = sum(target is not None for steps in tour.reached for target in steps)
    print(f'{tour.walks} walks, {sum(tour.taken.values())} steps, {visited} different ones, {dict(tour.taken)}')
