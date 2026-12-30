"""Run from this directory. python verify.py tlc.py [--mutate] uses the shared TLC runner."""

import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


def compact(path):
    nodes, edges = {}, []
    for line in path.read_text().splitlines():
        match = re.match(r'(-?\d+) -> (-?\d+)', line)
        if match:
            edges.append(match.groups())
        elif re.match(r'-?\d+ \[label=', line):
            label = line.split('",')[0].replace('\\"', '"')
            values = dict(re.findall(r'(\w+) = ("[^"]*"|<<[^>]*>>|\d+)', label))
            nodes[line.split()[0]] = (
                json.loads(values['area']),
                tuple(map(int, re.findall(r'-?\d+', values['s']))),
                tuple(map(int, re.findall(r'-?\d+', values['before']))),
                json.loads(values['input']),
                tuple(map(int, re.findall(r'-?\d+', values['out']))),
            )
    states = sorted(nodes.values())
    assert states and len(set(states)) == len(nodes)
    indices = {s: i for i, s in enumerate(states)}
    targets = [[] for _ in states]
    for start, end in edges:
        targets[indices[nodes[start]]].append(indices[nodes[end]])
    print(len(states), 'states,', len(edges), 'transitions')
    with open('graph.json', 'w', newline='\n') as file:
        json.dump([[*s, sorted(t)] for s, t in zip(states, targets)], file, separators=(',', ':'))
        file.write('\n')


def main():
    runner = [sys.executable, str(Path(sys.argv[1]).resolve()), '--heap', '512m']
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        shutil.copy('Voice.tla', root)
        shutil.copy('Voice.cfg', root)
        subprocess.run(runner + ['-dump', 'dot,actionlabels', 'graph.dot', 'Voice.tla'], cwd=root, check=True)
        compact(root / 'graph.dot')
        if '--mutate' in sys.argv:
            config = Path('Voice.cfg').read_text()
            faults = 'join full auth legacy select beat resume buffer wrong audio readd execute order ready epoch recovery retain stale live combined'.split()
            for name in faults:
                (root / f'{name}.cfg').write_text(config.replace('"none"', f'"{name}"'))
            subprocess.run(runner + ['--all', '.', *(f'{name}.cfg:Voice.tla' for name in faults)], cwd=root)
            properties = config.split('INVARIANTS ')[1].replace('PROPERTY ', '').split()
            assert len(faults) == len(properties) + 1
            for name, prop in zip(faults, properties):
                log = (root / f'{name}.log').read_text()
                expected = (
                    f'Invariant {prop} is violated' if name != 'live' else 'Temporal property EventuallyExecute was violated'
                )
                assert expected in log, log
            assert re.search(
                r'Invariant (EventOrder|Readiness|AdvanceEpoch|RecoveryEpoch|Retain) is violated',
                (root / 'combined.log').read_text(),
            )


if __name__ == '__main__':
    main()
