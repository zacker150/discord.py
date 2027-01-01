"""The state graphs of the model, for the library as it is on this branch. tests/update_walk.py compares the two.

usage: python graph.py <command that runs TLC> [NAME,NAME]  writes graphs/*.graph, which tests/ uses without Java
       python graph.py <command that runs TLC> [NAME,NAME] --check  compares them with the model instead

Only what the library has is kept, not the variables that the properties need. A graph has the states, and for each
state its steps as [number of the label, number of the next state].
"""

from __future__ import annotations

import hashlib
import json
import pathlib
import re
import sys
from typing import Any, Dict, List

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from run_all import RUNS, config, tlc  # noqa: E402

# The bugs of the model that are fixed on this branch. Whoever fixes one adds its name here and runs this script
LIBRARY = [
    'checks',
    'limits',
    'hooks',
    'Subcommands',
    'SlashGroup',
    'Parent',
    'Refused',
    'OldAliases',
    'SlashArguments',
    'Forgets',
]
VARIABLES = ['kind', 'place', 'setting', 'other', 'made', 'c', 'text', 'first', 'sent', 'same', 'run']
# What the others cover is left out: settings do not depend on the place, and Names has the descriptions. "enabled" is no
# part of Settings.cfg, since nothing keeps it. The library and the model have to agree on that too.
SMALLER: Dict[str, Dict[str, str]] = {
    'Names': {},
    'Aliases': {},
    'SlashGroups': {'Changes': '{"fallback", "guild"}'},
    'Settings': {'Places': '{"bot"}', 'Settings': '{"checks", "hooks", "limits", "enabled"}'},
    'Switch': {},
}
TOKEN = re.compile(r'\s*(<<|>>|:>|@@|\|->|\w+|"[^"]*"|[{}()\[\],])')


def parse(text: str) -> Any:
    """A TLA+ value. Tuples and sets become lists, and functions and records become dictionaries."""
    tokens = iter(TOKEN.findall(text) + ['end'])
    token = next(tokens)

    def take() -> str:
        nonlocal token
        taken, token = token, next(tokens, '')
        return taken

    def value() -> Any:
        start = take()
        if start in ('<<', '{'):
            items = []
            while token not in ('>>', '}'):
                items.append(value())
                if token == ',':
                    take()
            take()
            return items if start == '<<' else sorted(items)
        if start in ('[', '('):
            pairs = {}
            while token not in (']', ')'):
                key = take().strip('"')
                take()
                pairs[key] = value()
                if token in (',', '@@'):
                    take()
            take()
            return pairs
        return {'TRUE': True, 'FALSE': False}[start] if start in ('TRUE', 'FALSE') else start.strip('"')

    return value()


def source(name: str) -> str:
    """What the graph was made from. A test compares it, so that nobody changes the model and forgets the graphs."""
    texts = [(HERE / file).read_text(encoding='utf8') for file in ('CommandUpdate.tla', 'Graph.tla', f'{name}.cfg')]
    return hashlib.sha256(json.dumps([*texts, LIBRARY, SMALLER[name]]).encode()).hexdigest()


def write(command: str, name: str) -> str:
    changes = {**SMALLER[name], 'Fixed': '{' + ', '.join(f'"{bug}"' for bug in LIBRARY) + '}'}
    text = config(RUNS[name]._replace(changes=changes)).replace('SPECIFICATION Spec', 'SPECIFICATION LoggedSpec')
    text = text[: text.index('INVARIANTS')] + 'VIEW View\n'
    out = tlc(command, 'Graph.tla', text, '-noGenerateSpecTE').replace('\r', '')
    assert 'No error has been found' in out, out[-3000:]
    values: List[List[Any]] = [[] for _ in VARIABLES]
    known: Dict[str, int] = {}  # a value or a state, as text, to its number
    states: List[List[int]] = []
    labels: List[Any] = []
    steps: Dict[int, set] = {}

    def number(kind: str, value: Any, store: List[Any], item: Any = None) -> int:
        key = kind + json.dumps(value, sort_keys=True)
        if key not in known:
            known[key] = len(store)
            store.append(value if item is None else item)
        return known[key]

    def state(value: List[Any]) -> int:
        return number('state', value, states, [number(f'{i} ', v, values[i]) for i, v in enumerate(value)])

    initial = set()
    for line in sorted(set(re.findall(r'^"(<<.*>>)"$', out, re.M))):
        kind, *rest = parse(line.replace('\\"', '"'))
        if kind == 'init':
            initial.add(state(rest[0]))
        else:
            steps.setdefault(state(rest[1]), set()).add((number('label', rest[0], labels), state(rest[2])))
    graph = {
        'source': source(name),
        'variables': VARIABLES,
        'values': values,
        'labels': labels,
        'initial': sorted(initial),
        'states': states,
        'steps': [sorted(steps.get(i, ())) for i in range(len(states))],
    }
    return (
        '{\n' + ',\n'.join(f'"{key}":{json.dumps(value, separators=(",", ":"))}' for key, value in graph.items()) + '\n}\n'
    )


if __name__ == '__main__':
    failed = False
    for name in sys.argv[2].split(',') if len(sys.argv) > 2 and sys.argv[2] != '--check' else SMALLER:
        path = HERE / 'graphs' / f'{name}.graph'
        text = write(sys.argv[1], name)
        graph = json.loads(text)
        result = f'{len(graph["states"])} states, {sum(map(len, graph["steps"]))} steps'
        if '--check' in sys.argv:
            same = path.read_text(encoding='utf8') == text
            failed |= not same
            result += ', as in the model' if same else ', DIFFERENT FROM THE MODEL'
        else:
            path.write_text(text, encoding='utf8', newline='\n')
        print(f'{name:12} {result}', flush=True)
    sys.exit(failed)
