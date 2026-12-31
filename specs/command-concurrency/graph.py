"""The state graphs of the two models, in the form that tests/limits_walk.py compares the library with.

usage: python graph.py <command that runs TLC>          writes graphs/*.graph, which tests/ uses without Java
       python graph.py <command that runs TLC> --check  compares them with the models instead

TLC dumps every state and every step (-dump dot,actionlabels). Nothing is computed here that TLC did not write. Two
things are left out: the numbers of semaphores, and variables that never change.

A graph file has a line with facts about the graph, and then one line per state: the state, whether a run can begin there,
and its steps as [action, task or message, number of the state it leads to].
"""

from __future__ import annotations

import functools
import hashlib
import json
import pathlib
import re
import shlex
import subprocess
import sys
import tempfile
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

HERE = pathlib.Path(__file__).resolve().parent
CONCURRENCY, COOLDOWN = 'CommandConcurrency', 'CommandCooldown'
# The graphs for tests/. file: (module, config, constants that are smaller than in the config)
SMALL = {
    'concurrency-queue': (CONCURRENCY, 'CommandConcurrency', {'Keys': '{k1}', 'Waits': '{TRUE}', 'Limits': '{1}'}),
    'concurrency-keys': (CONCURRENCY, 'CommandConcurrency', {'Tasks': '{t1, t2}'}),
    'concurrency-instances': (CONCURRENCY, 'TwoInstances', {'Tasks': '{t1, t2}'}),
    'cooldown-fixed': (COOLDOWN, 'CommandCooldown', {'N': '2', 'LastTime': '103', 'Skews': '{3}'}),
    'cooldown-keys': (COOLDOWN, 'CooldownKeys', {'N': '2', 'LastTime': '103', 'Apis': '{"ext"}'}),
    'cooldown-dynamic': (COOLDOWN, 'CooldownDynamic', {'N': '2', 'LastTime': '104', 'Skews': '{3}'}),
    # A third message, after one that was refused and the end of the window. Here it does not matter that all lengths are one
    'cooldown-three': (
        COOLDOWN,
        'CooldownDynamic',
        {'N': '3', 'LastTime': '102', 'Pers': '{2}', 'Skews': '{0}', 'Apis': '{"app"}'},
    ),
}


class Concurrency(NamedTuple):
    """A state of CommandConcurrency. Tasks, instances, keys and semaphores are numbers from 0. Uses are (instance, key)."""

    limit: int
    wait: bool
    pc: Tuple[str, ...]  # for each task
    use: Tuple[Optional[Tuple[int, int]], ...]  # for each task; None while it is idle
    sem: Tuple[Optional[int], ...]  # for each task
    mapping: Tuple[Optional[int], ...]  # for each use, in order
    sems: Tuple[Tuple[int, Tuple[Optional[int], ...]], ...]  # (value, queue of tasks) of each semaphore that is in use
    freed: Tuple[bool, ...]  # for each task, whether user code gave the slot back


class Cooldown(NamedTuple):
    """A state of CommandCooldown. Times are in ticks after the start. Messages, instances and keys are numbers from 0."""

    api: str
    rate: int
    skew: int
    now: int
    pc: Tuple[str, ...]  # for each message
    stamp: Tuple[Optional[int], ...]  # for each message, like the next two; None if it is not sent or is decided
    use: Tuple[Optional[Tuple[int, int]], ...]
    per: Tuple[Optional[int], ...]
    bucket: Tuple[Optional[Tuple[int, int, int, int]], ...]  # for each use: window, tokens, last use, per
    open: Tuple[Tuple[Optional[Tuple[int, int, int]], ...], ...]  # for each use, its windows: start, per, accepted uses


class Graph(NamedTuple):
    facts: Dict[str, Any]
    states: List[Any]
    initial: List[int]
    steps: List[Dict[Tuple[str, Optional[int]], List[int]]]  # (action, who) -> states


def number_semaphores(sem, mapping, contents):
    """Name semaphores in the order in which the mapping and then the tasks refer to them, so that names do not matter."""
    names: Dict[Any, int] = {}
    for name in (*mapping, *sem):
        if name is not None:
            names.setdefault(name, len(names))
    return (
        tuple(None if name is None else names[name] for name in sem),
        tuple(None if name is None else names[name] for name in mapping),
        tuple(contents[name] for name in names),
    )


# Reading what TLC wrote

TOKEN = re.compile(r'\s*(<<|>>|:>|@@|\|->|-?\d+|\w+|"[^"]*"|[(){}\[\],])')


@functools.lru_cache(maxsize=None)
def parse(text: str) -> Any:
    """A TLA+ value. Tuples and sets become tuples, functions and records become dictionaries."""
    tokens = TOKEN.findall(text)
    position = 0

    def take(expected=None):
        nonlocal position
        token = tokens[position]
        position += 1
        assert expected in (None, token), text
        return token

    def items(end):
        found = []
        while tokens[position] != end:
            found.append(value())
            if tokens[position] == ',':
                take()
        take(end)
        return tuple(found)

    def value():
        token = take()
        if token == '<<':
            return items('>>')
        if token == '{':
            return items('}')
        if token == '[':
            record = {}
            while tokens[position] != ']':
                name = take()
                take('|->')
                record[name] = value()
                if tokens[position] == ',':
                    take()
            take()
            return record
        if token == '(':
            function = {}
            while True:
                key = value()
                take(':>')
                function[key] = value()
                if take() == ')':
                    return function
        if token[0] == '"':
            return token[1:-1]
        if token in ('TRUE', 'FALSE'):
            return token == 'TRUE'
        return int(token) if token.lstrip('-').isdigit() else token

    result = value()
    assert position == len(tokens), text
    return result


def in_order(function):
    """The values of a function, in the order of its arguments. TLC writes one on 1..n as a tuple."""
    return function if isinstance(function, tuple) else tuple(function[key] for key in sorted(function))


def concurrency_state(v) -> Concurrency:
    assert v['dropped'] == v['lost'] == v['stack'] == () and v['wrong'] is False
    tasks, uses = sorted(v['pc']), sorted(v['mapping'])
    instances, keys = (sorted({use[n] for use in uses}) for n in (0, 1))
    pc = in_order(v['pc'])
    contents = {
        n + 1: (value, tuple(tasks.index(t) if t else None for t in queue))
        for n, (value, queue) in enumerate(zip(v['value'], v['waiters']))
    }
    named = number_semaphores([s or None for s in in_order(v['sem'])], [s or None for s in in_order(v['mapping'])], contents)
    use = tuple(
        None if where == 'idle' else (instances.index(i), keys.index(k)) for where, (i, k) in zip(pc, in_order(v['key']))
    )
    return Concurrency(v['limit'], v['wait'], pc, use, *named, tuple(task in v['freed'] for task in tasks))


def cooldown_state(v) -> Cooldown:
    assert v['dropped'] == () and v['tooMany'] is v['wrong'] is v['misasked'] is False
    uses = sorted(v['bucket'])
    instances, keys = (sorted({use[n] for use in uses}) for n in (0, 1))
    waiting = [where not in ('unsent', 'done') for where in v['pc']]
    return Cooldown(
        v['api'],
        v['rate'],
        v['skew'],
        v['now'] - 100,
        v['pc'],
        tuple(at - 100 if known else None for known, at in zip(waiting, v['stamp'])),
        tuple((instances.index(i), keys.index(k)) if known else None for known, (i, k) in zip(waiting, v['use'])),
        tuple(per if known else None for known, per in zip(waiting, v['per'])),
        tuple(
            None if b['per'] < 0 else (b['win'] - 100, b['tok'], b['last'] - 100, b['per']) for b in in_order(v['bucket'])
        ),
        tuple(
            tuple(sorted((None if w['per'] < 0 else (w['start'] - 100, w['per'], w['n']) for w in windows), key=repr))
            for windows in in_order(v['open'])
        ),
    )


# Where a step of CommandConcurrency can leave the task that makes it. Other tasks only ever go from waiting to woken.
FAILED = {'idle', 'errFree'}
LEADS_TO = {
    'Arrive': {'checks'},
    'ChecksFail': FAILED,
    'TryAcquire': {'prep', 'waiting', *FAILED},
    'CancelWaiting': {'cancelled'},
    'CancelledRuns': FAILED,
    'WokenRuns': {'prep'},
    'WokenCancelled': FAILED,
    'PrepFails': FAILED,
    'PrepDone': {'body'},
    'OverrideFails': FAILED,
    'BodyEnds': {'after'},
    'SlashBodyFails': {'errHold'},
    'ErrorHandled': {'idle'},
    'AfterDone': {'idle'},
}
NOBODY = {'Tick', 'Query', 'Reset'}


def who(action, before, after) -> Optional[int]:
    """The task or message whose step this is. TLC 1.7.4 does not write it, so it comes from the states."""
    if action in NOBODY:
        return None
    if action == 'OwnRelease':
        [mover] = [n for n, (old, new) in enumerate(zip(before.freed, after.freed)) if new and not old]
        return mover
    [mover] = [
        n
        for n, (old, new) in enumerate(zip(before.pc, after.pc))
        if old != new and new in LEADS_TO.get(action, {'sent', 'key', 'factory', 'done'})
    ]
    return mover


NODE = re.compile(r'(-?\d+) \[label="(.*?)(?<!\\)"(,style = filled)?')
EDGE = re.compile(r'(-?\d+) -> (-?\d+) \[label="(\w+)(?:\((.*?)\))?"')


def read(path, convert) -> Graph:
    """The graph in a file that `TLC -dump dot,actionlabels` wrote."""
    found: Dict[str, Any] = {}  # TLC's name of a state -> state
    initial, edges = set(), []
    with open(path, encoding='utf-8') as file:
        for line in file:
            edge = EDGE.match(line)
            if edge:
                edges.append(edge.groups())
                continue
            node = NODE.match(line)
            if node:
                name, label, first = node.groups()
                if name not in found:
                    text = label.replace('\\"', '"').replace('\\\\', '\\')
                    # A long value has line breaks, and only a new variable begins with /\\
                    variables = (part.replace('\\n', ' ').split(' = ', 1) for part in text[3:].split('\\n/\\ '))
                    found[name] = convert({variable: parse(value) for variable, value in variables})
                if first:
                    initial.add(name)
            else:
                assert ' -> ' not in line and '/\\' not in line, line
    states = sorted(set(found.values()), key=repr)
    index = {state: n for n, state in enumerate(states)}
    # States that differ only in the numbers of semaphores are one state here. That is allowed only if TLC gave all of
    # them the same steps.
    outgoing: Dict[str, set] = {name: set() for name in found}
    for source, target, action, by in edges:
        mover = who(action, found[source], found[target])
        assert by is None or mover is None or int(re.findall(r'\d+', by)[0]) == mover + 1, (action, by, mover)
        outgoing[source].add((action, mover, index[found[target]]))
    steps: List[Any] = [None] * len(states)
    for name, state in found.items():
        n = index[state]
        assert steps[n] in (None, outgoing[name]), state
        steps[n] = outgoing[name]
    facts = {'tlc_states': len(found), 'tlc_steps': len(edges)}
    begin = sorted({index[found[name]] for name in initial})
    return Graph(facts, states, begin, [group(sorted(s, key=repr)) for s in steps])


def group(steps):
    result: Dict[Tuple[str, Optional[int]], List[int]] = {}
    for action, mover, target in steps:
        result.setdefault((action, mover), []).append(target)
    return result


# Running TLC


def config_text(config, changes=()):
    text = (HERE / f'{config}.cfg').read_text(encoding='utf-8')
    for name, value in dict(changes).items():
        text, count = re.subn(rf'^(\s*{name} = ).*$', lambda m: m.group(1) + value, text, flags=re.M)
        assert count == 1, name
    # run_all.py checks the properties. Here only the graph matters.
    return re.sub(r'^(INVARIANTS|PROPERTIES).*\n?', '', text, flags=re.M)


def digest(module, text):
    """Changes if the model or the config does, but not with the line endings of the checkout."""
    model = (HERE / f'{module}.tla').read_text(encoding='utf-8')
    return hashlib.sha256((model + text).encode()).hexdigest()


def dump(command, module, text, folder):
    """Let TLC write the graph for a config into a folder, and return the file."""
    folder = pathlib.Path(folder)
    (folder / 'Dump.cfg').write_text(text, encoding='utf-8')
    (folder / f'{module}.tla').write_text((HERE / f'{module}.tla').read_text(encoding='utf-8'), encoding='utf-8')
    arguments = ['-metadir', str(folder / 'states'), '-dump', 'dot,actionlabels', str(folder / 'graph.dot')]
    arguments += ['-config', str(folder / 'Dump.cfg'), str(folder / f'{module}.tla')]
    out = subprocess.run([*shlex.split(command), *arguments], stdout=subprocess.PIPE, stdin=subprocess.DEVNULL).stdout
    assert b'No error has been found' in out, out.decode(errors='replace')[-3000:]
    return folder / 'graph.dot'


def build(command, module, config, changes=()) -> Graph:
    text = config_text(config, changes)
    with tempfile.TemporaryDirectory(prefix='graph-') as folder:
        convert = concurrency_state if module == CONCURRENCY else cooldown_state
        graph = read(dump(command, module, text, folder), convert)
    graph.facts.update(module=module, config=config, changes=dict(changes), sha256=digest(module, text))
    return graph


# The files for tests/


def to_text(graph: Graph) -> str:
    """The first line has the facts, the second one the values of each field of a state and the names of the actions.

    Then there is a line for each state: the numbers of its values, and its steps, as action, mover (-1 for none) and
    target. An initial state has a * in front.
    """
    values: List[Dict[Any, int]] = [{} for _ in graph.states[0]]
    actions: Dict[str, int] = {}
    lines = []
    for n, (state, steps) in enumerate(zip(graph.states, graph.steps)):
        # As text, because 1 and True are the same key
        mine = [table.setdefault(dense(value), len(table)) for table, value in zip(values, state)]
        flat: List[int] = []
        for (action, mover), targets in steps.items():
            for target in targets:
                flat += [actions.setdefault(action, len(actions)), -1 if mover is None else mover, target]
        lines.append('*' * (n in graph.initial) + ' '.join(map(str, mine)) + '|' + ' '.join(map(str, flat)))
    tables = '[' + ','.join('[' + ','.join(table) + ']' for table in values) + ']'
    return '\n'.join([dense(graph.facts), f'[{tables},{dense(list(actions))}]', *lines]) + '\n'


def dense(value):
    return json.dumps(value, separators=(',', ':'))


def tuples(value):
    return tuple(map(tuples, value)) if isinstance(value, list) else value


def from_file(name) -> Graph:
    first, second, *lines = (HERE / 'graphs' / f'{name}.graph').read_text(encoding='utf-8').splitlines()
    facts, (values, actions) = json.loads(first), json.loads(second)
    values = [tuples(table) for table in values]
    kind = Concurrency if facts['module'] == CONCURRENCY else Cooldown
    states, initial, steps = [], [], []
    for n, line in enumerate(lines):
        if line.startswith('*'):
            initial.append(n)
        state, flat = line.lstrip('*').split('|')
        states.append(kind(*(table[int(number)] for table, number in zip(values, state.split()))))
        numbers = list(map(int, flat.split()))
        steps.append(group((actions[a], None if who < 0 else who, target) for a, who, target in zip(*[iter(numbers)] * 3)))
    return Graph(facts, states, initial, steps)


def up_to_date(name) -> bool:
    """Whether a file was made from the models and configs as they are now."""
    module, config, changes = SMALL[name]
    return from_file(name).facts['sha256'] == digest(module, config_text(config, changes))


if __name__ == '__main__':
    good = True
    for file, (module, config, changes) in SMALL.items():
        text = to_text(build(sys.argv[1], module, config, changes))
        path = HERE / 'graphs' / f'{file}.graph'
        if '--check' in sys.argv:
            same = path.read_text(encoding='utf-8') == text
            good = good and same
            print('same     ' if same else 'DIFFERENT', file)
        else:
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(text.encode())
            graph = from_file(file)
            print(
                file, len(graph.states), 'states', sum(len(t) for s in graph.steps for t in s.values()), 'steps', graph.facts
            )
    sys.exit(not good)
