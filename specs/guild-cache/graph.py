"""Writes all states of the Walk*.cfg configs and the steps between them to walks/*.graph, for tests/test_guild_cache_model.py.

usage: python graph.py NAME.dot...    each from   tlc -dump dot,actionlabels NAME -config NAME.cfg MODULE.tla

A file has one JSON value per line: the names of the variables, the different values of each, and for each state the
numbers of its values and of the states that can follow. The first state is the initial one.
"""

import json
import pathlib
import re
import sys

HERE = pathlib.Path(__file__).parent
TOKEN = re.compile(r'"[^"]*"|\|->|:>|@@|[{}\[\](),]|[\w]+')
IGNORED = {'changes', 'gaps', 'asks', 'reads', 'ghosts', 'missed', 'raised'}  # The library has nothing like them


def value(tokens):
    """A TLA+ value as JSON: sets become sorted lists, records and functions become objects."""
    token = tokens.pop(0)
    if token == '{' or token == '[':
        items = {}
        while tokens[0] not in '}]':
            key = value(tokens)
            if tokens[0] == '|->':
                tokens.pop(0)
                items[key] = value(tokens)
            else:
                items[key] = None
            if tokens[0] == ',':
                tokens.pop(0)
        tokens.pop(0)
        return sorted(items) if token == '{' else items
    if token == '(':
        items = {}
        while tokens[0] != ')':
            key = value(tokens)
            assert tokens.pop(0) == ':>'
            items[key] = value(tokens)
            if tokens[0] == '@@':
                tokens.pop(0)
        tokens.pop(0)
        return items
    if token in ('TRUE', 'FALSE'):
        return token == 'TRUE'
    return int(token) if token.isdigit() else token.strip('"')


def read(path):
    states, steps = {}, {}
    for line in path.open(encoding='utf-8'):
        if match := re.match(r'(-?\d+) \[label="(.*?)"(?:,style = filled)?\];?$', line.rstrip()):
            text = match[2].replace('\\n', '\n').replace('\\"', '"').replace('\\\\', '\\')
            fields = re.findall(r'^/\\ (\w+) = (.*?)(?=^/\\ \w+ = |\Z)', text, re.M | re.S)
            assert fields and match[1] not in states, line
            states[match[1]] = {name: value(TOKEN.findall(field)) for name, field in fields if name not in IGNORED}
        elif match := re.match(r'(-?\d+) -> (-?\d+) ', line):
            if match[1] != match[2]:
                steps.setdefault(match[1], {})[match[2]] = None
    return states, steps


def write(path):
    states, steps = read(path)
    # States that differ only in the counters are one
    names = list(next(iter(states.values())))
    values = [{} for _ in names]
    numbers, number, follow = {}, {}, {}
    for key, state in states.items():
        row = tuple(
            values[i].setdefault(json.dumps(state[name], sort_keys=True), len(values[i])) for i, name in enumerate(names)
        )
        number[key] = numbers.setdefault(row, len(numbers))
        follow.setdefault(number[key], {})
    for source, targets in steps.items():
        follow[number[source]].update((number[target], None) for target in targets)
    lines = [json.dumps(names), *('[' + ','.join(table) + ']' for table in values)]
    lines += [json.dumps([row, sorted(follow[n])], separators=(',', ':')) for row, n in numbers.items()]
    target = HERE / 'walks' / f'{path.stem}.graph'
    target.parent.mkdir(exist_ok=True)
    target.write_text('\n'.join(lines) + '\n', encoding='utf-8', newline='\n')
    print(f'{target.name}: {len(numbers)} states, {sum(map(len, follow.values()))} steps, {target.stat().st_size} bytes')


if __name__ == '__main__':
    for name in sys.argv[1:]:
        write(pathlib.Path(name))
