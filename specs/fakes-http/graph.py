"""Pack TLC's DOT dump without losing loops, action IDs, or observations."""

import json
import re
import subprocess
import sys
from pathlib import Path


def actions(state):
    return {7: range(1, 8), 2: range(8, 18), 1: range(18, 20)}[len(state)]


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
    # Append the step projection so existing webhook and quota node IDs stay stable.
    keys = sorted(nodes, key=lambda k: (len(nodes[k][0]) == 1, nodes[k]))
    index = {key: i for i, key in enumerate(keys)}
    assert nodes and nodes.keys() == edges.keys()
    rows = []
    for key in keys:
        state, op, output = nodes[key]
        targets = sorted(edges[key], key=lambda x: nodes[x][1])
        assert [nodes[t][1] for t in targets] == list(actions(state))
        rows.append(json.dumps([state, op, output, [index[t] for t in targets]], separators=(',', ':')))
    Path('graph.json').write_bytes(('[\n' + ',\n'.join(rows) + '\n]\n').encode())
    print(len(nodes), 'states,', sum(map(len, edges.values())), 'transitions')


def pack_nonce(path):
    nodes = {}
    edges = []
    for line in path.read_text(encoding='utf-8').splitlines():
        node = re.match(r'(-?\d+) \[label="([^"]+)"', line)
        if node:
            label = node[2]
            nodes[node[1]] = tuple(
                int(re.search(rf'{key} = (\d+)', label)[1]) for key in ('channel', 'binding', 'op', 'reply')
            )
        edge = re.match(r'(-?\d+) -> (-?\d+) \[label="(?:Send|Clear|InvalidSend)\(([^)]+)\)"', line)
        if edge:
            edges.append((edge[1], edge[2], int(edge[3].split(',')[-1])))

    states = {}
    for source, target, action in edges:
        channel, binding, op, reply = nodes[target]
        assert action == op
        results = states.setdefault(nodes[source][:2], {})
        result = [reply, channel, binding]
        assert results.setdefault(action, result) == result
    assert states.keys() == {node[:2] for node in nodes.values()}
    rows = []
    for state, results in sorted(states.items()):
        assert sorted(results) == list(range(1, 8))
        rows.append(json.dumps([state, [results[action] for action in sorted(results)]], separators=(',', ':')))
    Path('nonce-graph.json').write_bytes(('[\n' + ',\n'.join(rows) + '\n]\n').encode())
    print(f'{len(edges)} TLC edges project to {7 * len(rows)} request edges')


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
    # Check the whole action relation in isolation, without borrowing
    # another invariant or changing the independent specification.
    contracts = [
        (r'i = 11 /\ s[2] # 0 -> <<1,2>>', r'i = 11 /\ s[2] # 0 -> s'),
        ('i = 12 -> <<1,0>>', 'i = 12 -> s'),
        ('[] OTHER -> s', '[] i = 13 -> <<1,1>>\n           [] OTHER -> s'),
        ('404,10008', '404,10015'),
        (r'i \in {8,9,17}', r'i \in {9,17}'),
        ('ELSE g+1', 'ELSE g'),
        ('Dec(s[5]),0,s[6]', 'Dec(s[5]),0,0'),
        (r'i = 4 /\ s[4] = 1', 'FALSE'),
        ('IF hdr THEN Timer(i,Used(i)) ELSE 0', '0'),
        ('THEN s[j]+1 ELSE', 'THEN s[j] ELSE'),
        ('i = 14 -> <<0,s[2]>>', 'i = 14 -> <<0,0>>'),
        ('401,50027', '200,1'),
        (r'IF i \in {16,17} THEN <<502,0>>', 'IF i = 17 THEN <<502,0>>'),
        ('Blocked == s[6]+s[7] >= 2', 'Blocked == s[6]+s[7] >= 3'),
        ('s[6]+Count(i),s[7]', 's[6]+Count(i),0'),
        (r'IF i = 5 \/ Blocked', r'IF i \in {5,7} \/ Blocked'),
        ('1..7 ELSE 8..17', '1..6 ELSE 8..17'),
        ('1..7 ELSE 8..17', '1..7 ELSE 7..17'),
        ("op' = i", "op' = IF i = 3 THEN 2 ELSE i"),
        ('THEN 401 ELSE', 'THEN 403 ELSE'),
        ('IF i = 10 THEN s[2]', 'IF i = 10 THEN 1'),
        ('400,50006', '400,50035'),
        ('i = 12 -> <<1,0>>', 'i = 12 -> <<0,0>>'),
        ('i = 14 -> <<0,s[2]>>', 'i = 14 -> <<0,2>>'),
        ('g >= 3', 'g >= 2'),
        ('THEN 2 ELSE s[j+1]', 'THEN 1 ELSE s[j+1]'),
        ('Dec(s[3])', '0'),
        ('IF i = 7 THEN 403', 'IF i = 7 THEN 200'),
        ('full + 4 <= 20', 'full + 4 < 20'),
        ('full + 4 ELSE full', 'full + 4 ELSE full + 4'),
        ('Dec(full)', '0'),
        (r'(20-reset) \div 4', r'(23-reset) \div 4'),
        (r'(reset+9) \div 10', '1'),
        ('IF delay < 3 THEN 3 ELSE delay', 'delay'),
        ('IF delay < 3 THEN 3 ELSE delay', 'reset'),
    ]
    cases.extend(('Contracts', old, new) for old, new in contracts)
    implementation, properties = source.split('Matches(i, state, answer) ==')
    names = ['Limited', 'Exempt', 'Invalid', 'Quiet', 'Refill', 'Before']
    configs = []
    for n, prop in enumerate(names + [case[0] for case in cases], 1):
        model = source
        # Isolate a property so a different failure cannot mask a survivor.
        directive = 'INVARIANT' if prop in ('Limited', 'Quiet', 'Capacity', 'Retry', 'Contracts') else 'PROPERTY'
        cfg = config.split('INVARIANTS')[0] + f'{directive} {prop}\n'
        if n <= len(names):
            cfg = cfg.replace('Fault = 0', f'Fault = {n}')
        else:
            _, old, new = cases[n - len(names) - 1]
            assert implementation.count(old) == 1, old
            model = implementation.replace(old, new) + 'Matches(i, state, answer) ==' + properties
        name = f'Fault{n}'
        (folder / f'{name}.tla').write_text(model.replace('MODULE Rest', 'MODULE ' + name))
        (folder / f'{name}.cfg').write_text(cfg)
        configs.append(f'{name}.cfg:{name}.tla')
    subprocess.run([sys.executable, runner, '--heap', '512m', '--all', '.', *configs, '--', '-noGenerateSpecTE'], cwd=folder)
    for n, prop in enumerate(names + [case[0] for case in cases], 1):
        log = (folder / f'Fault{n}.log').read_text()
        assert re.search(rf'\b{prop} (is|was) violated', log), log


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--nonce':
        pack_nonce(Path(sys.argv[2]))
    elif len(sys.argv) == 2:
        pack(Path(sys.argv[1]))
    else:
        mutations(sys.argv[1], Path(sys.argv[2]))
