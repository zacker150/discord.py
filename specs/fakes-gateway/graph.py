"""Convert the complete TLC dot dump to sorted states and adjacency lists."""

import json
from pathlib import Path
import re
import sys


def convert(path):
    states = {}
    edges = []
    for line in path.read_text().splitlines():
        node = re.match(r'(-?\d+) \[label="(.*?)"', line)
        edge = re.match(r'(-?\d+) -> (-?\d+) ', line)
        if node:
            key, value = node.groups()
            parts = dict(re.findall(r'(turn|x) = (<<.*?>>)(?=\\n|$)', value))

            def decode(k):
                return json.loads(parts[k].replace('<<', '[').replace('>>', ']').lower())

            phase, log, owed, output = decode('x')
            action, toggle = decode('turn')
            sent = int(value.split('sent = ')[1].split('\\n')[0])
            low = int(value.split('low = ')[1].split('\\n')[0])
            states[key] = [phase, log, owed, action, output, toggle, sent, low]
        elif edge:
            edges.append(edge.groups())
        elif ' -> ' in line or 'label="x =' in line:
            raise ValueError(line)
    assert states and edges
    keys = sorted(states, key=states.__getitem__)
    index = {k: i for i, k in enumerate(keys)}
    rows = [[states[k], []] for k in keys]
    for source, target in edges:
        rows[index[source]][1].append(index[target])
    for _, links in rows:
        links.sort()
        assert links and len(links) == len(set(links))
    output = ''.join(json.dumps(row, separators=(',', ':')) + '\n' for row in rows)
    Path(__file__).with_name('gateway.graph').write_bytes(output.encode())
    print(len(rows), 'states,', len(edges), 'edges')


if __name__ == '__main__':
    convert(Path(sys.argv[1]))
