"""Run from this directory: python model.py /path/to/tlc.py [--mutate]."""

import re
import subprocess
import sys
import tempfile
from collections import defaultdict
from pathlib import Path


def compact(dot):
    nodes = {}
    edges = defaultdict(set)
    for line in dot.read_text().splitlines():
        edge = re.match(r'(-?\d+) -> (-?\d+)', line)
        if edge:
            edges[edge[1]].add(edge[2])
        elif 'result = <<' in line:
            fields = dict(re.findall(r'(\w+) = (\d+)', line))
            state = tuple(int(fields[key]) for key in ('age', 'ack', 'original', 'flags', 'sent', 'phase'))
            output = tuple(map(int, line.split('<<')[1].split('>>')[0].split(',')))
            nodes[line.split()[0]] = state, output

    # Factor out the last result ONLY after verifying identical successor sets.
    # Each row lists every possible last result, so the full graph is recoverable.
    incoming = defaultdict(set)
    rows = {}
    assert nodes.keys() == edges.keys()
    for key, (state, output) in nodes.items():
        incoming[state].add(output)
        row = sorted((nodes[target][1], nodes[target][0]) for target in edges[key])
        assert [out[0] for out, _ in row] == list(range(1, 12 if state[0] == 2 else 13))
        assert rows.setdefault(state, row) == row
    outputs = sorted({out for _, out in nodes.values()})
    states = sorted(rows)
    lines = [' '.join(str(i) for i in out) for out in outputs] + ['']
    for state in states:
        prefix = ' '.join(map(str, state))
        previous = ','.join(str(outputs.index(out)) for out in sorted(incoming[state]))
        steps = ' '.join(f'{outputs.index(out)}/{states.index(target)}' for out, target in rows[state])
        lines.append(f'{prefix} {previous} {steps}')
    print(len(nodes), 'states,', sum(map(len, edges.values())), 'edges,', len(rows), 'distinct stores')
    Path('graph.txt').write_bytes(('\n'.join(lines) + '\n').encode())


EDITS = [
    ('Reject(i,400,40060)', r'Empty(i,201,0) /\ UNCHANGED store'),
    ('Reject(i,404,10062)', r'Empty(i,200,0) /\ UNCHANGED store'),
    ('Reject(i,404,10015)', r'Empty(i,202,0) /\ UNCHANGED store'),
    ('Reject(i,404,10008)', r'Empty(i,200,0) /\ UNCHANGED store'),
    ('<<i,200,0,1,original,flags>>', '<<i,200,0,1,2,0>>'),
    ("flags' = Private(i)", "flags' = 0"),
    ('<<i,200,0,2,3,Private(i)>>', '<<i,200,0,1,2,0>>'),
    ('sent + 1', 'sent'),
    ('Reject(i,400,40094)', r'Empty(i,200,0) /\ UNCHANGED store'),
    ('Reject(i,400,50035)', r'Empty(i,200,0) /\ UNCHANGED store'),
    ('THEN 5 ELSE 4', 'THEN 4 ELSE 4'),
    ('THEN 200 ELSE 204', 'THEN 200 ELSE 201'),
    ('Reject(i,400,40060)', 'Reject(i,404,10062)'),
    ('Empty(i,204,0)', 'Empty(i,200,0)'),
    ('age + 1', '2'),
    ("<<i,200,0,3,0,flags'>>", '<<i,200,0,1,2,0>>'),
    ("<<i,200,0,1,2,flags'>>", "<<i,200,0,1,3,flags'>>"),
    ("<<i,200,0,1,3,flags'>>", '<<i,204,0,0,0,0>>'),
    ('<<i,200,0,2,3,Private(i)>>', '<<i,200,0,2,3,0>>'),
    ('Reject(i,404,10008)', 'Reject(i,400,10008)'),
    ('Reject(i,400,40094)', 'Reject(i,400,50035)'),
    ('Reject(i,400,50035)', 'Reject(i,404,10062)'),
    ("flags' = 0", "flags' = flags"),
    ("sent' = sent + 1", "sent' = 5"),
    ("original' = 3", "original' = 2"),
    ('Empty(12,0,0)', 'Empty(12,204,0)'),
    ("phase' = 1 - phase", "phase' = phase"),
    (r'UNCHANGED store /\ Empty(i,s,c)', r"UNCHANGED <<ack,original,sent>> /\ flags' = 0 /\ Empty(i,s,c)"),
]


def mutants(runner, tmp):
    config = Path('Interactions.cfg').read_text().splitlines()
    pairs = []
    for fault in ('Retry', 'Once', 'Prompt', 'Valid', 'Body', 'Delete', 'PrivateReply', 'Limit', 'Expires'):
        prop = 'Once' if fault == 'Retry' else fault
        cfg = tmp / (fault + '.cfg')
        key = 'INVARIANT' if prop == 'Limit' else 'PROPERTY'
        cfg.write_text(f'{config[0]}\nCONSTANT Fault = "{fault.replace("Reply", "")}"\n{key} {prop}\n')
        pairs.append(f'{cfg}:Interactions.tla')
    # Only mutate the transition relation. Keep the postconditions identical.
    source, contracts = Path('Interactions.tla').read_text().split('\\* Independent postconditions')
    for i, (before, after) in enumerate(EDITS):
        assert source.count(before) == 1, before
        name = f'Change{i}'
        module = tmp / (name + '.tla')
        cfg = tmp / (name + '.cfg')
        cfg.write_text(f'{config[0]}\n{config[1]}\nPROPERTY Exact\n')
        changed = source.replace(before, after).replace('MODULE Interactions', 'MODULE ' + name)
        module.write_text(changed + '\\* Independent postconditions' + contracts)
        pairs.append(f'{cfg}:{module}')
    subprocess.run([*runner, '--all', str(tmp), *pairs, '--', '-noGenerateSpecTE'])
    for pair in pairs:
        log = Path(pair.split(':')[0]).with_suffix('.log')
        reasons = [line for line in log.read_text().splitlines() if 'violated' in line]
        expected = 'Exact' if log.stem.startswith('Change') else 'Once' if log.stem == 'Retry' else log.stem
        assert reasons and expected in reasons[0], log.read_text()
        print(
            log.stem,
            reasons[0],
            *[
                line
                for line in log.read_text().splitlines()
                if 'distinct states found' in line or line.startswith('Finished in')
            ],
        )


if __name__ == '__main__':
    command = [sys.executable, sys.argv[1], '--heap', '768m']
    # Use relative paths for --all (the runner splits pairs at the colon).
    with tempfile.TemporaryDirectory(dir='.') as work:
        directory = Path(work).resolve().relative_to(Path.cwd())
        if '--mutate' in sys.argv:
            mutants(command, directory)
        else:
            graph = directory / 'graph.dot'
            subprocess.run([*command, '-dump', 'dot,actionlabels', str(graph), 'Interactions.tla'], check=True)
            compact(graph)
