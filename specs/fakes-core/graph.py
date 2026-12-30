"""Convert a complete TLC -dump dot,actionlabels graph to a stable adjacency list."""

import json
from pathlib import Path
import re
import sys


def convert(dot):
    states, edges = {}, []
    for line in dot.read_text().replace('\\"', '"').splitlines():
        vertex = re.match(r'(-?\d+) \[label="s = <<(.*?)>>"', line)
        edge = re.match(r'(-?\d+) -> (-?\d+) \[label="(.*?)",', line)
        if vertex:
            key, data = vertex.groups()
            states[key] = json.loads('[' + data.lower() + ']')
        elif edge:
            source, target, action = edge.groups()
            action = re.sub(r'Arrive\("(\w+)"\)', r'\1', action)
            edges.append((source, action.lower(), target))
        elif ' -> ' in line:
            raise ValueError(line)
    keys = sorted(states, key=states.__getitem__)
    index = {key: i for i, key in enumerate(keys)}
    rows = [[states[key], {}] for key in keys]
    for source, action, target in edges:
        links = rows[index[source]][1]
        assert action not in links
        links[action] = index[target]
    print(len(states), 'states,', len(edges), 'edges')
    output = ''.join(json.dumps(row, sort_keys=True, separators=(',', ':')) + '\n' for row in rows)
    Path(__file__).with_name('clock.graph').write_bytes(output.encode())


if __name__ == '__main__':
    convert(Path(sys.argv[1]))
