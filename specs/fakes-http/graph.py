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
    source = Path('Rest.tla').read_text()
    config = Path('Rest.cfg').read_text()
    cases = [
        ('Accounting', 's[6]+Count(i)', 's[6]+(IF Scope(i)=2 THEN 1 ELSE Count(i))'),
        ('Capacity', '2-Spend(i,Used(i))', '2'),
        ('Retry', 'IF k = 3 THEN 1', 'IF k = 3 THEN 999'),
        ('After', r'i \in {8,9,17}', r'i \in {8,9}'),
        ('Reopen', 'IF s[3] <= 1 THEN 0 ELSE s[2], Dec(s[3])', 's[2], s[3]'),
        ('Separate', 'IF i = 4 THEN 4 ELSE 2', '2'),
        ('Served', 'Global(i) == i # 5', 'Global(i) == TRUE'),
        ('Deleted', 'i = 14 -> <<0,s[2]>>', 'i = 14 -> s'),
    ]
    names = ['Limited', 'Exempt', 'Invalid', 'Quiet', 'Refill', 'Before']
    configs = []
    for n, prop in enumerate(names + [case[0] for case in cases], 1):
        model = source
        # Isolate a property so a different failure cannot mask a survivor.
        directive = 'INVARIANT' if prop in ('Limited', 'Quiet', 'Capacity', 'Retry') else 'PROPERTY'
        cfg = config.split('INVARIANTS')[0] + f'{directive} {prop}\n'
        if n <= len(names):
            cfg = cfg.replace('Fault = 0', f'Fault = {n}')
        else:
            _, old, new = cases[n - len(names) - 1]
            assert source.count(old) == 1
            model = source.replace(old, new)
        name = f'Fault{n}'
        (folder / f'{name}.tla').write_text(model.replace('MODULE Rest', 'MODULE ' + name))
        (folder / f'{name}.cfg').write_text(cfg)
        configs.append(f'{name}.cfg:{name}.tla')
    subprocess.run([sys.executable, runner, '--heap', '512m', '--all', '.', *configs, '--', '-noGenerateSpecTE'], cwd=folder)
    for n, prop in enumerate(names + [case[0] for case in cases], 1):
        log = (folder / f'Fault{n}.log').read_text()
        assert re.search(rf'\b{prop} (is|was) violated', log), log


if __name__ == '__main__':
    if len(sys.argv) == 2:
        pack(Path(sys.argv[1]))
    else:
        mutations(sys.argv[1], Path(sys.argv[2]))
