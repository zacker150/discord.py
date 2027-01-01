"""Random behaviors of the model, for tests/test_app_commands_translator_model.py to replay with the library.

usage: python traces.py <command that runs TLC> [--count 150] [--seed 1] [--out traces.txt]

TLC picks each step at random among those that the model allows (-simulate). Traces.cfg and TracesSync.cfg have the setups:
everything, and mostly syncs while the commands change. --count is for the first one, and the second one gets half of that. The file has one
line per behavior: the translator that is installed at the start, and the steps. A step is what happens, and what can be
seen in the library after it, as far as that has changed. Nothing is computed here that TLC did not write.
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
    """A record of TLA+ as a dict. Functions from 1 to n are tuples, and so lists. So are sets, which only have numbers."""
    text = re.sub(r'\{([\d, ]*)\}', r'<<\1>>', text)
    text = text.replace('<<', '\1').replace('>>', '\2').replace('[', '{').replace(']', '}')
    text = text.replace('\1', '[').replace('\2', ']')
    text = re.sub(r'(\w+) \|->', r'"\1":', text)
    return json.loads(re.sub(r'\b(TRUE|FALSE)\b', lambda m: m[0].lower(), text))


def view(state, before, failing):
    """What can be seen in the library. `failing` is the call whose load or unload raises in this step."""
    calls = state['call']
    client = state['client']
    if client == 'unload' and all(k['pc'] == 'done' for k in calls if k['what'] == 'close'):
        client = 'rest'  # the same step in the library
    seen = {
        'installed': state['installed'],
        'loaded': ''.join(sorted(t for t, live in state['live'].items() if live)),
        'client': client,
    }
    assert set(state['live'].values()) <= {0, 1}
    for c, k in enumerate(calls, 1):
        if k['pc'] in ('before', 'after'):
            seen[f'call {c}'] = f'unload {k["old"]}'
        elif k['pc'] == 'load':
            seen[f'call {c}'] = f'load {k["target"]}'
        elif k['pc'] == 'done' and k['what'] == 'set':
            result = {'failed': 'error', 'refused': 'refused'}.get(k['out'], 'ok')
            if before.get(f'call {c}') == 'error' or c == failing:
                result = 'error'  # the unload of the old translator has failed, and the new one is installed
            seen[f'call {c}'] = result
    for y, k in enumerate(state['sync'], 1):
        if k['pc'] == 'read':
            seen[f'sync {y}'] = f'asks {k["tr"]} {3 - k["left"]}'
        elif k['pc'] == 'send':
            # what the commands said: 0 at the start, and a new number for each change that doesn't take the last one back
            seen[f'sync {y}'] = f'sends {k["tr"]} {" ".join(map(str, k["seen"]))}'
        elif k['pc'] != 'idle':
            seen[f'sync {y}'] = k['pc']
    return seen


def what_happened(old, new):
    """The step between two states, or None if it can't be seen."""
    fault = new['faults'] > old['faults']
    if new['n'] > old['n']:
        call = new['call'][new['n'] - 1]
        if call['what'] == 'close':
            return ['voice is cancelled' if fault else 'voice ends']
        parents = [c for c, (a, b) in enumerate(zip(old['call'], new['call']), 1) if a['child'] != b['child']]
        return ['set', call['target'], *parents]
    if new['client'] != old['client']:
        if new['client'] == 'rest':
            return None
        waited = old['waits']
        steps = {
            'begun': 'close' if old['client'] == 'open' else 'waiting close again' if waited else 'close again',
            'voice': 'closing begins',
            'cancelled': 'closing never runs',
            'closed': 'close ends',
            'open': 'reopen',
        }
        return [steps[new['client']]]
    for c, (a, b) in enumerate(zip(old['call'], new['call']), 1):
        if b['forClose'] and not a['forClose']:
            return ['await close', c]
        if a['pc'] != b['pc']:
            if not fault:
                return ['hook returns', c]
            return ['hook is cancelled' if b['what'] == 'close' and new['cut'] else 'hook fails', c]
    if new['readies'] > old['readies']:
        return ['ready']
    if new['changes'] > old['changes']:
        return ['commands change', new['tree']]
    for y, (a, b) in enumerate(zip(old['sync'], new['sync']), 1):
        if a == b:
            continue
        if a['pc'] == 'idle':
            return ['sync', y]
        if a['pc'] == 'send':
            return ['upload arrives', y]
        # A translation that is not the last one leads to the next one, unless it fails
        fails = fault or a['left'] > 1 and (b['pc'] != 'read' or b['left'] != a['left'] - 1)
        return ['translation fails' if fails else 'translation', y]
    raise ValueError(f'unknown step from {old} to {new}')


def convert(text):
    """A behavior that TLC wrote, as a line of the file."""
    texts = re.findall(r'^STATE_\d+ ==\s*(?:/\\ )?s = (.*?)(?=^\s*$|^STATE|^=|\Z)', text, re.M | re.S)
    states = [parse(' '.join(state.split())) for state in texts]
    seen = view(states[0], {}, None)
    steps = []
    for old, new in zip(states, states[1:]):
        if old == new:
            continue
        step = what_happened(old, new)
        now = view(new, seen, step[1] if step and step[0] in ('hook fails', 'hook is cancelled') else None)
        # null: no longer there
        changed = {key: now.get(key) for key in {**seen, **now} if seen.get(key) != now.get(key)}
        assert step or not changed, (old, new)
        if step:
            steps.append([*step, changed])
        seen = now
    return json.dumps([states[0]['installed'], steps], separators=(',', ':'))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('command')
    parser.add_argument('--count', type=int, default=150)
    parser.add_argument('--depth', type=int, default=45)
    parser.add_argument('--seed', type=int, default=1)
    parser.add_argument('--out', default=str(HERE / 'traces.txt'))
    options = parser.parse_args()
    lines = []
    for config, count in (('Traces.cfg', options.count), ('TracesSync.cfg', options.count // 2)):
        with tempfile.TemporaryDirectory() as folder:
            for name in ('CommandTranslator.tla', config):
                shutil.copy(HERE / name, folder)
            target = (pathlib.Path(folder) / 'trace').as_posix()
            # fmt: off
            arguments = [
                '-simulate', f'num={count},file={target}', '-depth', str(options.depth), '-seed', str(options.seed),
                '-workers', '1', '-config', config, 'CommandTranslator.tla',
            ]
            # fmt: on
            subprocess.run(shlex.split(options.command) + arguments, cwd=folder, check=True)
            files = sorted(
                pathlib.Path(folder).glob('trace_*'), key=lambda file: [int(n) for n in re.findall(r'\d+', file.name)]
            )
            lines += [convert(file.read_text()) for file in files]
    pathlib.Path(options.out).write_text('\n'.join(lines) + '\n', newline='\n')
    print(f'{len(lines)} behaviors, {sum(len(json.loads(line)[1]) for line in lines)} steps')
