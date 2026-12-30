"""Pack TLC's DOT dump without losing loops, action IDs, or observations."""

import json
import re
import subprocess
import sys
from pathlib import Path


def pack(path):
    nodes = {}
    edges = {}
    for line in path.read_text(encoding='utf-8').splitlines():
        edge = re.match(r'(-?\d+) -> (-?\d+)', line)
        if edge:
            edges.setdefault(edge[1], []).append(edge[2])
        elif re.match(r'-?\d+ \[label=', line):
            label = line.split('"')[1]
            state, output = (re.search(key + r' = <<(.*?)>>', label) for key in ('s', 'out'))
            op = re.search(r'op = (\d+)', label)
            assert state and output and op
            nodes[line.split()[0]] = [
                [int(v) for v in re.findall(r'\d+', state[1])],
                int(op[1]),
                [int(v) for v in re.findall(r'-?\d+', output[1])],
            ]
    keys = sorted(nodes, key=nodes.__getitem__)
    index = {key: i for i, key in enumerate(keys)}
    assert nodes and nodes.keys() == edges.keys()
    rows = []
    for key in keys:
        state, op, output = nodes[key]
        targets = sorted(edges[key], key=lambda x: nodes[x][1])
        assert [nodes[t][1] for t in targets] == list(range(1, 8) if len(state) == 7 else range(8, 18))
        rows.append(json.dumps([state, op, output, [index[t] for t in targets]], separators=(',', ':')))
    Path('graph.json').write_bytes(('[\n' + ',\n'.join(rows) + '\n]\n').encode())
    print(len(nodes), 'states,', sum(map(len, edges.values())), 'transitions')


def mutations(runner, folder):
    folder = folder.resolve()
    folder.mkdir(exist_ok=True, parents=True)
    configs = []
    for fault in range(1, 7):
        config = folder / f'Fault{fault}.cfg'
        config.write_text(Path('Rest.cfg').read_text().replace('Fault = 0', f'Fault = {fault}'))
        configs.append(config.name + ':Rest.tla')
    (folder / 'Rest.tla').write_bytes(Path('Rest.tla').read_bytes())
    subprocess.run([sys.executable, runner, '--heap', '512m', '--all', '.', *configs, '--', '-noGenerateSpecTE'], cwd=folder)
    for fault in range(1, 7):
        log = (folder / f'Fault{fault}.log').read_text()
        assert 'violated' in log, log


if __name__ == '__main__':
    if len(sys.argv) == 2:
        pack(Path(sys.argv[1]))
    else:
        mutations(sys.argv[1], Path(sys.argv[2]))
