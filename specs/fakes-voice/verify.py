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


CONTRACT_EDITS = [
    ('ELSE <<1,2>>', 'ELSE <<1,1>>'),
    ('<<c,1,1,', '<<1,1,1,'),
    ('Step("state",[s EXCEPT ![2]=0],<<1>>)', 'Step("state",[s EXCEPT ![2]=0,![3]=0],<<1>>)'),
    ('Step("same",s,<<1>>)', 'Step("same",Zero,<<1>>)'),
    ('Step("leave",Zero,<<1>>)', 'Step("leave",s,<<1>>)'),
    ('Step("open",Phase(1),<<8>>)', 'Step("open",Phase(1),<<>>)'),
    ('Step("identify",Phase(2),<<2>>)', 'Step("identify",Phase(2),<<2,2>>)'),
    ('Step("select",Phase(3),<<4>>)', 'Step("select",Phase(3),<<>>)'),
    ('Step("cut",Phase(P+3),', 'Step("cut",[s EXCEPT ![1]=P+3,![4]=0],'),
    ('Step("beat",[s EXCEPT ![4]=Sent]', 'Step("beat",[s EXCEPT ![4]=Sent,![5]=0]'),
    ('Step("misspeak",Say(2),<<>>)', 'Step("misspeak",s,<<>>)'),
    ('Step("audio",[s EXCEPT ![5]=@+1]', 'Step("audio",s'),
    ('Step("evict",[s EXCEPT ![3]=@+1]', 'Step("evict",[s EXCEPT ![3]=Sent]'),
    ('Step("duplicateReady",s,<<>>)', 'Step("duplicateReady",Phase(3),<<22>>)'),
    ('Step("overlap",s,<<-1>>)', 'Step("overlap",Phase(3),<<22>>)'),
    ('Step("sole",<<4,0,0,0,0>>,<<24,21>>)', 'Step("sole",<<4,1,0,0,0>>,<<>>)'),
    ('Step("fresh",<<1,1,0,0,0>>,<<30>>)', 'Step("fresh",<<1,2,0,0,0>>,<<>>)'),
    ('Step("oldBeat",[s EXCEPT ![4]=0],<<4006>>)', 'Step("oldBeat",s,<<6>>)'),
    ('Step("push",<<2,1,1,3,0>>,', 'Step("push",<<2,1,1,2,0>>,'),
    ('Reject(i,c) == Step(i,Phase(8)', 'Reject(i,c) == Step(i,s'),
]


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
            faults = 'join full auth legacy select beat resume buffer wrong audio readd execute order ready epoch recovery retain stale push live combined'.split()
            # Isolate each named property, including liveness, from the stronger contracts.
            config = config.replace(' Contracts', '')
            modules = []
            for index, (old, new) in enumerate(CONTRACT_EDITS):
                name = f'M{index}'
                model = Path('Voice.tla').read_text()
                assert model.count(old) == 1, old
                (root / f'{name}.tla').write_text(model.replace(old, new).replace('MODULE Voice', 'MODULE ' + name))
                (root / f'{name}.cfg').write_text(Path('Voice.cfg').read_text())
                modules.append(f'{name}.cfg:{name}.tla')
            for name in faults:
                (root / f'{name}.cfg').write_text(config.replace('"none"', f'"{name}"'))
            subprocess.run(runner + ['--all', '.', *(f'{name}.cfg:Voice.tla' for name in faults), *modules], cwd=root)
            for index in range(len(modules)):
                log = (root / f'M{index}.log').read_text()
                assert 'Invariant Contracts is violated' in log, log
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
