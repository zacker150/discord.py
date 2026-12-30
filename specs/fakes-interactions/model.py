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


def mutants(runner, tmp):
    config = Path('Interactions.cfg').read_text().splitlines()
    pairs = []
    for fault in ('Retry', 'Once', 'Prompt', 'Valid', 'Body', 'Delete', 'PrivateReply', 'Limit', 'Expires'):
        prop = 'Once' if fault == 'Retry' else fault
        cfg = tmp / (fault + '.cfg')
        key = 'INVARIANT' if prop == 'Limit' else 'PROPERTY'
        cfg.write_text(f'{config[0]}\nCONSTANT Fault = "{fault.replace("Reply", "")}"\n{key} {prop}\n')
        pairs.append(f'{cfg}:Interactions.tla')
    subprocess.run([*runner, '--all', str(tmp), *pairs, '--', '-noGenerateSpecTE'])
    for pair in pairs:
        log = Path(pair.split(':Interactions')[0]).with_suffix('.log')
        reasons = [line for line in log.read_text().splitlines() if 'violated' in line]
        assert reasons, log.read_text()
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
