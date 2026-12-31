"""Compares every recorded reply with the rule in `rate_limits.py`. Reads the folder that the scripts got as `--out`.

In a bucket that counts by steps, `Reset-After` alone gives `Remaining`: how many steps still fit. In a fixed window it can't."""

import collections
import json
import math
import pathlib
import sys

buckets = collections.defaultdict(list)
total = refused = 0
for file in pathlib.Path(sys.argv[1]).glob('*.jsonl'):
    for line in file.open(encoding='utf8'):
        record = json.loads(line)
        total += 1
        refused += record['status'] == 429
        if record['limit'] and record['scope'] != 'shared':
            buckets[record['bucket'], record['limit']].append(record)
print(f'{total} replies, {refused} of them 429s')
sums = collections.Counter()
for (_, limit), records in sorted(buckets.items(), key=lambda item: -len(item[1])):
    step = max((r['after'] for r in records if r['remaining'] == limit - 1), default=None)
    if step is None or len(records) < 2:
        continue
    fits = 0
    for r in records:
        room = (limit * step - r['after']) / step
        # The times are rounded, and Discord's clocks differ by some milliseconds
        slack = max(0.012 / step, 1e-6)
        fits += max(math.floor(room - slack), 0) <= r['remaining'] <= math.floor(room + slack)
    kind = 'steps' if fits == len(records) else 'fixed window'
    sums[kind] += len(records)
    labels = ', '.join(sorted({r['label'].split('/')[0].strip() if '/' in r['label'] else r['label'] for r in records}))
    print(f'  {limit:4.0f} x {step:7.3f} s: {fits:3} of {len(records):3} fit, {kind}: {labels[:90]}')
print(dict(sums))
