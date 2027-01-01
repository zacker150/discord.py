"""The state graph of the model with every bug fixed, for tests/test_event_waiters_model.py.

usage: python graph.py <command that runs TLC>          writes waiters.graph, which the test uses without Java
       python graph.py <command that runs TLC> --check  compares it with the model instead

TLC dumps every state and every step. Three things are left out here:
- Bookkeeping that the properties need, but that no step depends on. This is checked: states that differ only in it must
  have the same steps.
- States in which `dispatch` is between two waiters. No user code runs there, so a step goes on to the next state in which a
  check or the event loop has control.
- Timeouts. They end a wait like a cancellation.

Lines of the file: the hash of the model, and how many states and steps TLC found. The values of the four parts of what can
be seen of a state. The steps, as [action, waiter or answer]. Then a line for each state: the numbers of its values, and for
each of its steps the number of the step and the states it can lead to.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import pathlib
import shlex
import subprocess
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
FILE = HERE / 'waiters.graph'
CONFIG = """SPECIFICATION SafeSpec
CONSTANTS
    w1 = w1
    w2 = w2
    Waiters = {w1, w2}
    Timed = {}
    Readies = {}
    Listeners = {}
    MaxEvents = 2
    MaxDepth = 2
    MaxCloses = 0
    MaxClears = 0
    LoopEnds = FALSE
    Eager = FALSE
    Socket = FALSE
    Mutant = ""
    Fixed = {"OwnCancel", "BadAnswer", "CancelledAnswer", "NestedEvent", "JoinsEvent", "EndedKept", "NeverStarted", "ClosedLoop", "ClosedKept", "ListenerSkipped", "OldLoop", "ClosedWait", "ClearInCheck"}
CHECK_DEADLOCK FALSE
"""
WAITERS = ('w1', 'w2')


def digest():
    """Changes if the model does, but not with the line endings of the checkout."""
    return hashlib.sha256(((HERE / 'EventWaiters.tla').read_text(encoding='utf-8') + CONFIG).encode()).hexdigest()


def convert(state):
    """(what can be seen of a state, the rest that its steps depend on, whether `dispatch` is between two waiters)"""
    listed = state['lists'][state['key'] - 1] if state['key'] else ()
    waiters = [[state[name][w] for name in ('fut', 'got', 'task', 'outcome')] for w in WAITERS]
    stack = state['stack']
    seen = [waiters, [WAITERS.index(w) for w in listed], [[c['ev'], c['w']] for c in stack], sorted(state['handled'])]
    rest = [[state['why'][w] for w in WAITERS], sorted(state['sched']), state['begun'], [[c['todo'], c['i']] for c in stack]]
    return json.dumps(seen), json.dumps(rest), bool(stack) and stack[-1]['phase'] == 'loop'


def read(path):
    """The lines of the graph file, from the file that TLC wrote."""
    spec = importlib.util.spec_from_file_location('limits_graph', HERE.parent / 'command-concurrency' / 'graph.py')
    assert spec and spec.loader
    dot = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = dot
    spec.loader.exec_module(dot)

    states, edges, first = {}, {}, None
    with open(path, encoding='utf-8') as file:
        for line in file:
            edge, node = dot.EDGE.match(line), dot.NODE.match(line)
            if edge:
                source, target, action, by = edge.groups()
                edges.setdefault(source, set()).add((action, (by or '').replace('\\"', ''), target))
            elif node and node[1] not in states:
                text = node[2].replace('\\"', '"').replace('\\\\', '\\')
                variables = (part.replace('\\n', ' ').split(' = ', 1) for part in text[3:].split('\\n/\\ '))
                states[node[1]] = convert({name: dot.parse(value) for name, value in variables})
                if node[3]:
                    assert first is None
                    first = node[1]

    def rests_at(name):
        while states[name][2]:
            [(action, _, name)] = edges[name]
            assert action in ('Visit', 'AfterLoop'), action
        return name

    found = {}
    for name, (seen, rest, moving) in states.items():
        if moving:
            continue
        steps = {}
        for action, by, target in edges.get(name, ()):
            steps.setdefault((action, by), set()).add(states[rests_at(target)][:2])
        assert found.setdefault((seen, rest), steps) == steps, (seen, rest)
    order = sorted(found, key=lambda state: (state != states[first][:2], state))
    index = {state: n for n, state in enumerate(order)}
    header = {'sha256': digest(), 'tlc_states': len(states), 'tlc_steps': sum(map(len, edges.values()))}
    states_and_steps = []
    for state in order:
        steps = [[action, by, sorted(index[t] for t in targets)] for (action, by), targets in sorted(found[state].items())]
        states_and_steps.append((json.loads(state[0]), steps))
    return encode(header, states_and_steps)


def encode(header, states):
    values, names, lines = [{}, {}, {}, {}], {}, []
    for seen, steps in states:
        mine = [table.setdefault(json.dumps(value), len(table)) for table, value in zip(values, seen)]
        flat = [[names.setdefault((action, by), len(names)), *targets] for action, by, targets in steps]
        lines.append(' '.join(map(str, mine)) + ''.join('|' + ' '.join(map(str, step)) for step in flat))
    tables = [[json.loads(value) for value in table] for table in values]
    first = [json.dumps(line, separators=(',', ':')) for line in (header, tables, list(names))]
    return '\n'.join([*first, *lines]) + '\n'


def load():
    """The first line of the file, and [what can be seen, [[action, waiter or answer, states], ...]] of each state."""
    header, tables, names, *lines = FILE.read_text(encoding='utf-8').splitlines()
    tables, names = json.loads(tables), json.loads(names)
    states = []
    for line in lines:
        mine, *steps = ([int(number) for number in part.split()] for part in line.split('|'))
        states.append([[table[n] for table, n in zip(tables, mine)], [[*names[n], targets] for n, *targets in steps]])
    return json.loads(header), states


def build(command):
    with tempfile.TemporaryDirectory(prefix='graph-') as folder:
        config, out = pathlib.Path(folder, 'Dump.cfg'), pathlib.Path(folder, 'graph.dot')
        config.write_text(CONFIG, encoding='utf-8')
        pathlib.Path(folder, 'EventWaiters.tla').write_bytes((HERE / 'EventWaiters.tla').read_bytes())
        arguments = ['-metadir', str(pathlib.Path(folder, 'states')), '-dump', 'dot,actionlabels', str(out)]
        arguments += ['-config', str(config), str(pathlib.Path(folder, 'EventWaiters.tla'))]
        text = subprocess.run([*shlex.split(command), *arguments], stdout=subprocess.PIPE, stdin=subprocess.DEVNULL).stdout
        assert b'No error has been found' in text, text.decode(errors='replace')[-3000:]
        return read(out)


if __name__ == '__main__':
    text = build(sys.argv[1])
    print(text.count('\n') - 3, 'states', len(text), 'bytes', text[:150].splitlines()[0])
    if '--check' in sys.argv:
        same = FILE.read_text(encoding='utf-8') == text
        print('same' if same else 'DIFFERENT')
        sys.exit(not same)
    FILE.write_bytes(text.encode())
