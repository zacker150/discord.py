"""Random use of max_concurrency and cooldowns, with more tasks, keys and time than the models have.

The oracles are the properties in specs/command-concurrency/README.md, not the models. Set LIMITS_LONG=1 for more.
"""

import collections
import os
import random
from typing import Any, Dict, NamedTuple, Optional, Set

import discord
import pytest
from discord.ext import commands
from hypothesis import given, settings, strategies as st

from fakes.clock import wall
from limits_walk import QUERIES, REFUSED, Ask, Cooldowns, Crash, Limits, StockOrder, exactly

LONG = os.getenv('LIMITS_LONG') == '1'


def fuzz(examples):
    return settings(max_examples=5000 if LONG else examples, derandomize=True, deadline=None, database=None)


number = st.integers(0, 9999)

# max_concurrency


class Limit:
    """Checks the properties of max_concurrency after each callback of a stock event loop."""

    def __init__(self, tasks, instances, keys, limit, wait, **options):
        self.world = Limits(tasks, instances, keys, limit, wait, **options)
        self.order = StockOrder(self.world, self.look)
        self.limit, self.wait = limit, wait
        self.pc = ('idle',) * tasks
        self.queues = collections.defaultdict(list)  # use -> who waits, in the order they came
        self.seen = collections.Counter()

    def look(self, who):
        state, _ = self.world.project()
        running = collections.Counter()
        slots = collections.Counter()  # also those of waiters that got one but have not run yet
        waiting = collections.defaultdict(list)
        for task, (pc, use) in enumerate(zip(state.pc, state.use)):
            running[use] += pc in ('prep', 'body', 'errHold') and not state.freed[task]
            slots[use] += pc in ('prep', 'body', 'errHold', 'woken') and not state.freed[task]
            if pc in ('waiting', 'cancelled'):
                waiting[use].append(task)
        for use, name in zip(self.world.uses, state.mapping):
            assert running[use] <= self.limit, 'LimitRespected'
            assert 'waiting' not in {state.pc[task] for task in waiting[use]} or (self.wait and slots[use] == self.limit), (
                'WaitsOnlyWhenFull'
            )
            if name is None:
                alive = [task for task in waiting[use] if state.pc[task] == 'waiting']
                assert not slots[use] and not alive, 'an entry is missing'
                continue
            value, queue = state.sems[name]
            assert value + slots[use] == self.limit, 'SlotsAccounted'
            assert slots[use] or waiting[use], 'NoIdleEntry'
            assert None not in queue and set(queue) <= set(waiting[use]), 'NoDeadFutures'
            alive = [task for task in queue if state.pc[task] == 'waiting']
            assert not (alive and value), 'somebody waits for a free slot'
        for task, (old, new) in enumerate(zip(self.pc, state.pc)):
            use = state.use[task]
            if new == 'waiting' and old != 'waiting':
                assert old != 'woken', 'WokenWaiterRuns'
                self.queues[use].append(task)
            elif old == 'waiting' and new != 'waiting':
                # Those that came before it do not wait anymore, or were cancelled
                if new == 'woken':
                    [queue] = [queue for queue in self.queues.values() if task in queue]
                    assert queue[0] == task, 'the order'
                for queue in self.queues.values():
                    if task in queue:
                        queue.remove(task)
            self.seen[old, new] += old != new
        for task, errors in self.world.gates.errors.items():
            for error in [*errors, *self.world.gates.raised(task)]:
                while len(error) == 2 and isinstance(error[1], tuple):  # a wrapper with the original error
                    error = error[1]
                assert issubclass(error[0], (discord.DiscordException, Crash)), f'the library fails with {error}'
            refusals = [error for error in errors if error[0] is REFUSED]
            if refusals:
                assert not self.wait and running[self.world.arrived[task]] == self.limit, 'RefusedOnlyWhenFull'
                assert exactly(refusals, self.world.told(REFUSED)), refusals
                self.seen['refused'] += 1
        self.world.gates.errors.clear()
        self.pc = state.pc

    def end(self):
        """EveryInvocationEnds: once user code ends, everybody gets a turn, and nothing stays."""
        world = self.world
        for _ in range(20 * world.tasks):
            if not world.gates.at:
                break
            for who in list(world.gates.at):
                self.order.put(who, 'ok', 1)
            self.order.run()
        state, _ = world.project()
        assert set(state.pc) == {'idle'}, 'EveryInvocationEnds'
        assert set(state.mapping) == {None}
        world.check_idle(state)
        world.close()


@fuzz(20)
@given(
    st.integers(1, 9),
    st.integers(1, 2),
    st.integers(1, 4),
    st.integers(1, 4),
    st.booleans(),
    st.booleans(),
    st.booleans(),
    st.booleans(),
    st.sampled_from(['command', 'hybrid group', 'group']),
    st.lists(st.lists(st.tuples(number, number), min_size=1, max_size=8), min_size=20, max_size=60),
)
def test_limit_with_any_events(tasks, instances, keys, limit, wait, above, direct, one_context, kind, bursts):
    check = Limit(tasks, instances, keys, limit, wait, above=above, direct=direct, one_context=one_context, kind=kind)
    for burst in bursts:
        for choice, number in burst:
            possible = check.order.possible()
            if possible:
                check.order.put(*possible[choice % len(possible)], number)
        check.order.run()
        if len(burst) == 5:
            check.world.update()
    check.end()


@pytest.mark.parametrize('seed', range(40 if LONG else 4))
def test_limit_for_long(seed):
    rng = random.Random(seed)
    wait = seed % 2 == 0
    kind = ('command', 'hybrid group', 'group')[seed // 2 % 3]
    # At most 8 slots for 12 tasks
    instances, keys, limit = rng.choice([(1, 1, 4), (1, 2, 3), (1, 4, 2), (2, 1, 3), (2, 2, 2), (2, 4, 1)])
    options = dict(above=seed % 3 == 0, direct=seed % 4 < 2, one_context=seed % 5 == 1, kind=kind)
    check = Limit(12, instances, keys, limit, wait, **options)
    for _ in range(5000 if LONG else 400):
        for _ in range(rng.randint(1, 8)):
            possible = check.order.possible()
            if possible:
                check.order.put(*rng.choice(possible), rng.randrange(10**6))
        check.order.run()
        if rng.random() < 0.05:
            check.world.update()
    if wait:
        for change in (('waiting', 'woken'), ('waiting', 'cancelled'), ('woken', 'body' if check.world.direct else 'prep')):
            assert check.seen[change] > 2, f'the test is weak: {change}'
    else:
        assert check.seen['refused'] > 20, 'the test is weak'
    check.end()


# Cooldowns

TICK = 0.125  # seconds. Both Discord's milliseconds and floats can hold it


class Window(NamedTuple):
    start: int
    per: int
    uses: int

    def covers(self, at):
        # Also a message that was sent before the window began. That is the exception in CommandCooldown.tla
        return at < self.start + self.per


class Oracle:
    """Checks the properties of cooldowns, only by what was accepted, refused, asked and answered.

    `windows` has all windows that explain the decisions about each user so far, like `open` in CommandCooldown.tla. There
    can be more than one after a message from a window that is over by the clock: the window counts, or is forgotten.
    None is no window.
    """

    def __init__(self, api, instances, keys, rate, per, **options):
        self.world = Cooldowns(api, instances, keys, rate, per, tick=TICK, **options)
        self.world.begin(new=True)
        self.rate, self.now, self.skew = rate, 0, 0
        self.windows: Dict[Any, Set[Optional[Window]]] = collections.defaultdict(lambda: {None})
        self.messages = {}  # those that are not decided: use, time, length
        self.count = 0
        self.seen = collections.Counter()

    def shared(self, use):
        """Who shares a cooldown with this user."""
        return (use[0], 0) if self.world.type is commands.BucketType.default else use

    def tick(self, ticks, skew):
        self.now += ticks
        self.skew = skew
        self.world.set_time(self.now, skew)

    def send(self, use, per):
        self.world.play(Ask('send', self.count, use, per))
        self.messages[self.count] = use, self.now, per
        self.count += 1

    def go_on(self, who, kind):
        stage = self.world.gates.at[who][0]
        use, at, per = self.messages[who]
        self.world.asked.clear()
        self.world.play(Ask(kind, who))
        decision = self.world.decisions.pop(who, None)
        ended = self.world.gates.tasks[who].done()
        # app_commands awaits the factory, so there the gate says that it is asked
        asked = not ended and self.world.gates.at[who][0] == 'factory' or stage == 'sent' and bool(self.world.asked)
        if kind == 'ok' and stage != 'factory' and self.world.per is None and (asked or ended):
            self.check_factory(use, at, asked)
        if not ended:
            assert decision is None and kind == 'ok'
            return
        del self.messages[who]
        if kind != 'ok':
            assert decision is None
            return
        assert decision is not None, 'EveryMessageDecided'
        self.decide(use, at, per, decision, stage)

    def is_over(self, window):
        return window is None or self.now >= window.start + window.per

    def check_factory(self, use, at, asked):
        windows = self.windows[self.shared(use)]
        if asked:
            assert any(map(self.is_over, windows)), 'FactoryDecides: asked although a cooldown is running'
        else:
            assert any(w and w.covers(at) for w in windows), 'FactoryDecides: not asked for a new cooldown'

    def decide(self, use, at, per, decision, stage):
        self.seen[decision.accepted] += 1
        found = set()
        for window in self.windows[self.shared(use)]:
            covered = window is not None and window.covers(at)
            if not decision.accepted:
                if covered and window.uses >= self.rate:
                    if exactly(decision, self.world.refused(window.per, window.start + window.per - at)):
                        found.add(window)
            elif per == 0 and stage == 'factory':
                found.add(window)  # the factory said that there is no cooldown, even if one has begun since
            else:
                if covered and window.uses < self.rate:
                    found.add(window._replace(uses=window.uses + 1))
                if self.is_over(window):
                    found.add(Window(at, per, 1) if per else window)
        name = 'CooldownRespected' if decision.accepted else 'RefusedForAReason'
        assert found, f'{name}: {decision} for a message sent at {at}, with {self.windows[self.shared(use)]}'
        self.windows[self.shared(use)] = found

    def ask(self, query, use, at, per):
        answer = self.world.play(Ask(query, None, use, per, at))
        if query == 'reset_cooldown':
            self.windows[self.shared(use)] = {None}
            return
        possible = []
        for window in self.windows[self.shared(use)]:
            left = 0.0
            if window is not None and window.covers(at) and window.uses >= self.rate:
                left = (window.start + window.per - at) * TICK
            possible += [left] if not self.is_over(window) else [left, 0.0]
        if query == 'is_on_cooldown':
            possible = [left > 0 for left in possible]
        assert any(exactly(answer, one) for one in possible), f'QueriesAnswered: {query} gives {answer}'
        self.seen['asked on cooldown'] += max(possible) > 0

    def end(self):
        for who in list(self.messages):
            while who in self.messages:
                self.go_on(who, 'ok')
        self.world.close()


def play(oracle, api, instances, keys, lengths, events):
    """Events are (choice, a, b) numbers."""
    for choice, a, b in events:
        use = (a % instances, b % keys)
        waiting = sorted(oracle.messages)
        if choice < 15:
            # Mostly small steps, so that many uses fall into one window
            oracle.tick(a % (4 if b // 4 % 8 else max(lengths) + 2), (0, 0, 40, 1000)[b % 4])
        elif choice < 35 or not waiting:
            oracle.send(use, lengths[(a + b) % len(lengths)])
        elif choice < 80 or api == 'app':
            oracle.go_on(waiting[a % len(waiting)], 'ok' if b % 10 else ('error', 'crash', 'cancel')[a % 3])
        else:
            query = (*QUERIES, *QUERIES, *QUERIES, 'reset_cooldown')[b % 7]
            if b % 50 == 0:
                oracle.world.update()
            oracle.ask(query, use, max(0, oracle.now - a % 12), lengths[b % len(lengths)])


@fuzz(100)
@given(
    st.sampled_from(['ext', 'app']),
    st.integers(1, 2),
    st.integers(1, 4),
    st.integers(1, 4),
    st.lists(st.integers(0, 40), min_size=1, max_size=4),
    st.booleans(),
    st.booleans(),
    st.lists(st.tuples(st.integers(0, 99), number, number), min_size=60, max_size=150),
)
def test_cooldown_with_any_events(api, instances, keys, rate, lengths, above, everybody, events):
    fixed = len(lengths) == 1 and lengths[0] > 0
    options = dict(above=above and api == 'ext', everybody=everybody and fixed and api == 'ext')
    oracle = Oracle(api, instances, keys, rate, lengths[0] if fixed else None, **options)
    with wall(oracle.world.discord.local):
        play(oracle, api, instances, keys, lengths, events)
        oracle.end()


@pytest.mark.parametrize('seed', range(48 if LONG else 12))
def test_cooldown_for_long(seed):
    rng = random.Random(seed)
    api, instances, keys, rate = ('ext', 'app')[seed % 2], rng.randint(1, 2), rng.randint(2, 4), rng.randint(1, 3)
    lengths = [rng.randint(4, 30)] if seed % 3 == 0 else [0, 5, 13, 30]
    events = [(rng.randrange(100), rng.randrange(10**6), rng.randrange(10**6)) for _ in range(30000 if LONG else 2500)]
    options = dict(above=seed % 4 == 0, everybody=seed % 12 == 6)
    oracle = Oracle(api, instances, keys, rate, lengths[0] if len(lengths) == 1 else None, **options)
    with wall(oracle.world.discord.local):
        play(oracle, api, instances, keys, lengths, events)
        assert oracle.seen[True] > 20 and oracle.seen[False] > 20, 'the test is weak'
        assert api == 'app' or oracle.seen['asked on cooldown'] > 5, 'the test is weak'
        oracle.end()
