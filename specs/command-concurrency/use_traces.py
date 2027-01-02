"""Random behaviors of GroupUse.tla, for tests/test_ext_commands_group_use_model.py to replay with the library.

usage: python use_traces.py <command that runs TLC> [--count 400] [--seed 1] [--out use_traces.txt]

TLC picks each step at random among those that the model allows (-simulate). In most of these behaviors nothing much happens:
the extension is gone before the message comes, or the use fails at once. So TLC makes ten times as many, and the file has
those with the most steps after the message. The file has one line per behavior: when each
group runs its callback, which groups have their subcommand, and the steps. A step is what happens, and what can be seen in
the library after it. Nothing is computed here that TLC did not write.
"""

import argparse
import json
import pathlib
import re
import shlex
import shutil
import subprocess
import tempfile

HERE = pathlib.Path(__file__).resolve().parent


def parse(text):
    """A value of TLA+: records are dicts, and sequences and sets are lists."""
    text = re.sub(r'(?<!\|->)\{', '[', text).replace('}', ']')
    text = re.sub(r'\[(?=\s*\w+ \|->)', '{', text)
    # Only records are closed by a ] that no [ has opened
    out, stack = [], []
    for char in text.replace('<<', '[').replace('>>', ']'):
        if char in '[{':
            stack.append(char)
        elif char == ']' and stack.pop() == '{':
            char = '}'
        out.append(char)
    text = re.sub(r'(\w+) \|->', r'"\1":', ''.join(out))
    return json.loads(re.sub(r'\b(TRUE|FALSE)\b', lambda m: m[0].lower(), text))


def view(state):
    """Where the use is, the subcommand that it found, the callbacks that began, the root of the bot, and the old groups."""
    use, bot = state['use'], state['bot']
    where = use['pc']
    if where in ('prepare', 'body', 'after'):
        where += f' {use["at"] + 2 * use["other"]}'
    elif where == 'done':
        where = f'{use["out"]} {use["event"]}'
    found = None
    if use['pc'] == 'body':
        found = {'-': 0, 'own': use['at'] + 1, 'other': use['at'] + 3}[use['next']]
    root = ('new' if bot['new'] else 'old') if bot['loaded'] else None
    return [where, found, use['ran'], root, bot['has']]


def what_happened(old, new):
    for name, word in (('cancels', 'cancel'), ('faults', 'fail')):
        if new[name] > old[name]:
            return [word]
    a, b = old['bot'], new['bot']
    if new['changes'] > old['changes']:
        if a['reload'] != b['reload']:
            return ['reload']
        if a['loaded'] and not b['loaded']:
            return ['unload']
        ((group, has),) = [(n, new) for n, (old, new) in enumerate(zip(a['has'], b['has']), 1) if old != new]
        return ['remove', group] if has == '-' else ['add', group, has]
    if a['reload'] != b['reload']:
        return ['reload ends' if b['new'] else 'reload fails']
    assert a == b and old['use'] != new['use'], (old, new)
    return ['message' if old['use']['pc'] == 'none' else 'go on']


def convert(text):
    """A behavior that TLC wrote, as a line of the file."""
    states = []
    text = re.sub(r'^\\\*.*', '', text, flags=re.M)  # the name of each step
    for state in re.findall(r'^STATE_\d+ ==(.*?)(?=^STATE|^=|\Z)', text, re.M | re.S):
        values = re.findall(r'/\\ (\w+) = (.*?)(?=/\\ \w+ = |\Z)', ' '.join(state.split()))
        states.append({name: parse(value) for name, value in values})
    steps = [[what_happened(a, b), view(b)] for a, b in zip(states, states[1:]) if a != b]
    return json.dumps([states[0]['kinds'], states[0]['bot']['has'], steps], separators=(',', ':'))


def length(line):
    """How many steps come after the message."""
    steps = [what[0] for what, _ in json.loads(line)[2]]
    return len(steps) - steps.index('message') if 'message' in steps else 0


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('command')
    parser.add_argument('--count', type=int, default=400)
    parser.add_argument('--depth', type=int, default=40)
    parser.add_argument('--seed', type=int, default=1)
    parser.add_argument('--out', default=str(HERE / 'use_traces.txt'))
    options = parser.parse_args()
    with tempfile.TemporaryDirectory() as folder:
        for name in ('GroupUse.tla', 'UseTraces.cfg'):
            shutil.copy(HERE / name, folder)
        target = (pathlib.Path(folder) / 'trace').as_posix()
        # fmt: off
        arguments = [
            '-simulate', f'num={options.count * 10},file={target}', '-depth', str(options.depth), '-seed', str(options.seed),
            '-workers', '1', '-config', 'UseTraces.cfg', 'GroupUse.tla',
        ]
        # fmt: on
        subprocess.run(shlex.split(options.command) + arguments, cwd=folder, check=True)
        files = sorted(
            pathlib.Path(folder).glob('trace_*'), key=lambda file: [int(n) for n in re.findall(r'\d+', file.name)]
        )
        lines = dict.fromkeys(convert(file.read_text()) for file in files)
        lines = sorted(lines, key=length, reverse=True)[: options.count]
    pathlib.Path(options.out).write_text('\n'.join(lines) + '\n', newline='\n')
    print(f'{len(lines)} behaviors, {sum(len(json.loads(line)[2]) for line in lines)} steps')
