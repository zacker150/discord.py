"""The state graphs of HelpUse.tla and HelpRegistration.tla, for the library as it is on this branch. tests/help_walk.py
compares them with the library.

usage: python graph.py <command that runs TLC> [--check | --big]

It writes graphs/*.graph, which the tests use without Java. With --check it compares them with the model instead. With
--big it also writes graphs that take longer and are not in the repository. The tests use them if they are there.

A graph has what a test can see in each state, and the steps of each state as [number of the label, number of the next
state].
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import pathlib
import re
import shlex
import subprocess
import sys
import tempfile
from typing import Any, Dict, List

HERE = pathlib.Path(__file__).resolve().parent

# The bugs of the models that are fixed on this branch. Whoever fixes one adds its name here and runs this script
LIBRARY: List[str] = [
    'CheckOrder',
    'OwnCopy',
    'OwnHandler',
    'OwnPages',
    'CogStays',
    'CogHooks',
    'DirectUse',
    'KeepsChecks',
    'SendCancel',
    'HidesCancel',
    'OnlyOwnCommand',
    'OwnListing',
    'LoggedCog',
    'OldName',
]
ALL = '{"prefix", "send", "direct", "again"}'
TWO = {'Uses': '{1, 2}', 'Limit': 'FALSE', 'Cogs': '{1}', 'Hearing': '{{1}}', 'MaxMoves': '0', 'MaxFaults': '0'}
# Too big for the repository. The script makes them with --big
BIG: Dict[str, Dict[str, str]] = {'moves': {**TWO, 'Kinds': '{"prefix"}', 'MaxMoves': '1'}}
GRAPHS: Dict[str, Dict[str, str]] = {
    'kinds': {**TWO, 'Kinds': ALL},
    'faults': {**TWO, 'Kinds': '{"prefix"}', 'Cogs': '{}', 'Hearing': '{{}}', 'MaxFaults': '1', 'Limit': 'TRUE'},
    'alone': {
        'Uses': '{1}',
        'Kinds': ALL,
        'Cogs': '{1, 2}',
        'Hearing': '{{}, {1}, {1, 2}}',
        'MaxMoves': '2',
        'MaxFaults': '1',
        'Limit': 'TRUE',
    },
    'same-name': {'NameOf': 'SameName', 'MaxCalls': '4'},
    'other-name': {'NameOf': 'OtherName', 'MaxCalls': '4'},
}


def files(name: str) -> List[str]:
    """The model, and the module that prints it."""
    return (
        ['HelpRegistration.tla', 'RegistrationGraph.tla']
        if 'NameOf' in {**GRAPHS, **BIG}[name]
        else ['HelpUse.tla', 'Graph.tla']
    )


def config(name: str) -> str:
    values = {**{**GRAPHS, **BIG}[name], 'Fixed': '{' + ', '.join(f'"{bug}"' for bug in LIBRARY) + '}', 'Wrong': '{}'}
    lines = [f'  {name} {"<-" if name == "NameOf" else "="} {value}\n' for name, value in values.items()]
    return 'SPECIFICATION LoggedSpec\nCHECK_DEADLOCK FALSE\nCONSTANTS\n' + ''.join(lines)


def source(name: str) -> str:
    """What the graph was made from. A test compares it, so that nobody changes the model and forgets the graphs."""
    texts = [(HERE / file).read_text(encoding='utf8') for file in files(name)]
    return hashlib.sha256(json.dumps([*texts, config(name)]).encode()).hexdigest()


def parts(text: str) -> List[str]:
    """The elements of a tuple."""
    found, depth, start = [], 0, 2
    for token in re.finditer(r'<<|>>|[\[\](){},]', text):
        if token[0] == ',':
            if depth == 1:
                found.append(text[start : token.start()].strip())
                start = token.end()
        else:
            depth += 1 if token[0] in '<<[({' else -1
    return [*found, text[start:-2].strip()]


def parse(text: str) -> Any:
    """What tests can see: tuples, sets, words and numbers as JSON."""
    text = re.sub(r'\{(.*?)\}', lambda match: str(sorted(map(int, filter(None, match[1].split(','))))), text)
    text = text.replace('<<', '[').replace('>>', ']')
    return json.loads(text.replace('TRUE', 'true').replace('FALSE', 'false'))


def read(name: str, out: str) -> str:
    """The graph in what TLC printed."""
    assert 'No error has been found' in out, out[-3000:]
    seen: Dict[str, int] = {}
    places: Dict[str, int] = {}
    view: Dict[int, int] = {}
    steps: Dict[int, set] = {}
    initial = set()

    def state(text: str, what: str = '') -> int:
        number = places.setdefault(text, len(places))
        if what:
            view[number] = seen.setdefault(json.dumps(parse(what), separators=(',', ':')), len(seen))
        return number

    # Sorted, so that the numbers are the same each time
    lines = [parts(line.replace('\\"', '"')) for line in sorted(set(re.findall(r'^"(<<.*>>)"\r?$', out, re.M)))]
    for kind, place, *rest in lines:
        if kind == '"init"':
            initial.add((state(place, rest[1]), rest[0]))
        else:
            steps.setdefault(state(place), set()).add((*parse(rest[0]), state(rest[1], rest[2])))
    labels = sorted({(who, what) for each in steps.values() for who, what, _ in each}, key=str)
    graph = {
        'labels': labels,
        'initial': sorted((number, parse(how)) for number, how in initial),
        'states': [view[number] for number in range(len(places))],
        'steps': [
            sorted((labels.index((who, what)), to) for who, what, to in steps.get(number, ()))
            for number in range(len(places))
        ],
    }
    texts = [f'"{key}":{json.dumps(value, separators=(",", ":"))}' for key, value in graph.items()]
    return ',\n'.join([f'{{"source":"{source(name)}"', *texts, '"seen":[' + ',\n'.join(seen) + ']}\n'])


def run(command: str, name: str) -> str:
    with tempfile.TemporaryDirectory(prefix='tlc-') as folder:
        path = pathlib.Path(folder, 'run.cfg')
        path.write_text(config(name), encoding='utf8')
        options = ['-noGenerateSpecTE', '-metadir', folder, '-config', str(path), files(name)[1]]
        ran = subprocess.run([*shlex.split(command), *options], cwd=HERE, stdout=subprocess.PIPE, stdin=subprocess.DEVNULL)
    return read(name, ran.stdout.decode(errors='replace'))


if __name__ == '__main__':
    failed = False
    (HERE / 'graphs').mkdir(exist_ok=True)
    names = [*GRAPHS, *(BIG if '--big' in sys.argv else ())]
    with concurrent.futures.ThreadPoolExecutor() as pool:
        texts = list(pool.map(lambda name: run(sys.argv[1], name), names))
    for name, text in zip(names, texts):
        path = HERE / 'graphs' / f'{name}.graph'
        graph = json.loads(text)
        result = f'{len(graph["states"])} states, {sum(map(len, graph["steps"]))} steps'
        if '--check' in sys.argv:
            same = path.read_text(encoding='utf8') == text
            failed |= not same
            result += ', as in the model' if same else ', DIFFERENT FROM THE MODEL'
        else:
            path.write_text(text, encoding='utf8', newline='\n')
        print(f'{name:10} {result}')
    sys.exit(failed)
